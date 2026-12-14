`default_nettype none

// Generic per-key realized variance on a fixed time grid. Over one
// (key, time)-sorted stream of the 3-word BUILD/PROBE records the as-of core
// reads, samples each key's BUILD records on the grid g_i = i * 2**cfg_shift,
// i in [0, cfg_last]. Grid point i takes the value of the key's last build with
// time <= g_i (a build exactly on a grid point counts for it); it is undefined
// before the key's first build, and the last build carries to every later point
// up to cfg_last. A build past g_last moves no point. The sampled value is
// payload_a + payload_b as a 33-bit sum (for quotes {bid, ask} that is twice
// the midpoint, so nothing rounds). Probe records are skipped, so a host-merged
// two-source stream feeds the core unchanged.
//
// Input records (atomic; input_last only legal on w2):
//   w0 = {rec_type[31:0], key[31:0]}         rec_type bit0: 0=build, 1=probe
//   w1 = time[63:0]                          signed INT64, host-rebased so g_0 = 0
//   w2 = {payload_b[31:0], payload_a[31:0]}
//
// One 2-word record per run of equal keys (any record type opens the run):
//   r0 = {count[31:0], key[31:0]}   consecutive grid pairs both defined
//   r1 = total[63:0]                sum of (v_i - v_{i-1})**2 over those pairs
// An unchanged step is still a pair, so count is what a variance divides by.
//
// Streaming form: a record at time t resolves the grid points strictly before
// it, k = clamp(ceil(t / 2**shift), 0, last + 1), with the value carried from
// the previous build. Every resolved run shares one value, so a record adds at
// most one square: the change from the last resolved point to the carried
// value. The count needs no per-point work: a key whose first build resolves
// from index k_first has last - k_first pairs (none when k_first > last). State
// is one carried value, one resolved value and two indices, reset on key
// change; bounded, one pass, no per-key table.
//
// The datapath pipelines behind the 3-word intake: t - 1, the shift, the
// clamp, one stage of loop-carried state update, a registered 34x34 square
// (input, product and output registers, DSP-mapped) and a single-add
// accumulate, so a record is accepted every third cycle -- the 64-bit word
// rate. Key records queue in a small FIFO behind the accumulator; intake
// reserves a slot per possible key record, so the fixed-latency pipeline never
// stalls and backpressure lands on input_ready.
//
// Squares of 34-bit steps reach 2**66 and their sum can leave INT64: an
// accumulate that would is ERR_RANGE, never a wrap. The batch drains to
// input_last and closes out with the error; records not yet emitted are
// dropped (an error close-out invalidates the batch). A record torn by
// input_last before w2 is ERR_STREAM. On success output_last rides the final
// record and a success close-out follows. Config is read directly and must be
// held stable for the job. Matches dau_core.temporal.grid_sampled_variance.
module dau_grid_sampled_variance (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic [5:0]  cfg_shift,   // grid step = 2**shift
    input  wire logic [31:0] cfg_last,    // index of the last grid point
    input  wire logic        input_valid,
    output logic             input_ready,
    input  wire logic [63:0] input_data,
    input  wire logic        input_last,
    output logic             output_valid,
    input  wire logic        output_ready,
    output logic [63:0]      output_data,
    output logic             output_last,
    output logic             status_valid,
    input  wire logic        status_ready,
    output logic             status_error,
    output logic [7:0]       status_error_code,
    output logic [63:0]      record_count
);
    localparam logic [7:0] ERR_STREAM = 8'd2;
    localparam logic [7:0] ERR_RANGE = 8'd3;
    // key records between intake and the output: 8 covers the pipeline latency
    // at one key per record, so reservation never throttles a ready sink
    localparam int QUEUE_DEPTH = 8;
    localparam int QW = $clog2(QUEUE_DEPTH);

    typedef enum logic [2:0] {
        S_W0,
        S_W1,
        S_W2,
        S_CLOSE,   // input done: drain the pipeline and the queue, then close out
        S_STATUS
    } state_t;

    state_t state;

    // intake
    logic               have_key;
    logic [31:0]        last_key;
    logic [31:0]        r_key;
    logic               r_probe;
    logic               r_new_key;
    logic signed [63:0] r_time;
    logic [QW:0]        reserved;      // key records reserved, not yet emitted
    logic               stream_error;
    logic               range_error;

    // P1: t - 1 and the sampled value
    logic               p1_valid;
    logic               p1_probe;
    logic               p1_new_key;
    logic               p1_last;
    logic [31:0]        p1_key;
    logic signed [64:0] p1_tm1;
    logic signed [32:0] p1_value;
    // P2: (t - 1) >>> shift
    logic               p2_valid;
    logic               p2_probe;
    logic               p2_new_key;
    logic               p2_last;
    logic [31:0]        p2_key;
    logic signed [64:0] p2_sh;
    logic signed [32:0] p2_value;
    // P3: k, the grid points strictly before t
    logic               p3_valid;
    logic               p3_probe;
    logic               p3_new_key;
    logic               p3_last;
    logic [31:0]        p3_key;
    logic [32:0]        p3_k;
    logic signed [32:0] p3_value;

    // P4: the live key's state
    logic               have_group;
    logic [31:0]        cur_key;
    logic [32:0]        next_idx;      // grid points below this are resolved
    logic [32:0]        first_k;       // the first defined grid point
    logic               carry_def;     // a build has been seen
    logic signed [32:0] carry;         // the last build's value
    logic               prev_def;      // grid point next_idx - 1 is defined
    logic signed [32:0] grid_val;      // ... and its value
    logic               flush_pending; // close the final key next cycle
    // P4 token
    logic               d_valid;
    logic               d_square;
    logic               d_close;
    logic               d_final;
    logic               d_has_first;
    logic [31:0]        d_key;
    logic [32:0]        d_first_k;
    logic signed [33:0] d_diff;
    // Q1, Q2: the registered square
    logic               q1_valid;
    logic               q1_square;
    logic               q1_close;
    logic               q1_final;
    logic [31:0]        q1_key;
    logic [31:0]        q1_count;
    logic signed [67:0] q1_prod;
    logic               q2_valid;
    logic               q2_square;
    logic               q2_close;
    logic               q2_final;
    logic [31:0]        q2_key;
    logic [31:0]        q2_count;
    logic signed [67:0] q2_prod;
    // Q3: the accumulator, always < 2**63
    logic [62:0]        acc;

    // key-record queue: {final, total, count, key}
    logic [128:0]       queue [QUEUE_DEPTH];
    logic [QW-1:0]      wr_ptr;
    logic [QW-1:0]      rd_ptr;
    logic [QW:0]        queued;
    logic               emit_r1;       // r0 is out; r1 goes next

    logic input_fire;
    logic output_fire;
    logic status_fire;
    logic key_change;
    logic reserve;
    logic busy;
    logic halt;
    logic past_last;
    logic [32:0] k_next;
    logic [32:0] last_plus_one;
    logic signed [33:0] step;
    logic [63:0] acc_sum;
    logic acc_overflow;
    logic [62:0] acc_next;
    logic push;
    logic pop;
    logic emit_start;
    logic [128:0] head;

    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    assign status_fire = status_valid && status_ready;

    // a record may close the previous key and the last record also closes its
    // own, so a record starts only with two slots free; once the batch is
    // invalid nothing is queued and intake just drains to input_last
    assign input_ready = (state == S_W1) || (state == S_W2)
        || ((state == S_W0) && (range_error || (reserved <= (QW + 1)'(QUEUE_DEPTH - 2))));

    assign key_change = !have_key || (input_data[31:0] != last_key);
    assign reserve = input_fire && !range_error
        && (((state == S_W0) && !input_last && have_key && key_change) || ((state == S_W2) && input_last));
    assign busy = p1_valid || p2_valid || p3_valid || flush_pending || d_valid || q1_valid || q2_valid;
    assign halt = range_error || stream_error;

    // k = clamp(((t - 1) >>> shift) + 1, 0, last + 1)
    assign last_plus_one = {1'b0, cfg_last} + 33'd1;
    assign past_last = (|p2_sh[63:32]) || (p2_sh[31:0] >= cfg_last);
    assign k_next = p2_sh[64] ? 33'd0 : (past_last ? last_plus_one : ({1'b0, p2_sh[31:0]} + 33'd1));

    assign step = 34'(carry) - 34'(grid_val);

    assign acc_sum = {1'b0, acc} + {1'b0, q2_prod[62:0]};
    assign acc_overflow = q2_square && ((|q2_prod[67:63]) || acc_sum[63]);
    assign acc_next = q2_square ? acc_sum[62:0] : acc;

    assign push = q2_valid && q2_close && !range_error && !acc_overflow;
    assign head = queue[rd_ptr];
    assign emit_start = !emit_r1 && (!output_valid || output_ready) && (queued != '0) && !halt;
    assign pop = emit_r1 && (!output_valid || output_ready);

    // the queue is plain storage (no reset) so it maps to distributed RAM
    always_ff @(posedge clk) begin
        if (push) begin
            queue[wr_ptr] <= {q2_final, 1'b0, acc_next, q2_count, q2_key};
        end
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            reset_stream_state();
        end else begin
            if (output_fire) begin
                output_valid <= 1'b0;
            end

            // P1, launched by w2
            p1_valid <= input_fire && (state == S_W2);
            if (input_fire && (state == S_W2)) begin
                p1_key <= r_key;
                p1_probe <= r_probe;
                p1_new_key <= r_new_key;
                p1_last <= input_last;
                p1_tm1 <= {r_time[63], r_time} - 65'sd1;
                p1_value <= 33'(signed'(input_data[31:0])) + 33'(signed'(input_data[63:32]));
            end
            // P2
            p2_valid <= p1_valid;
            p2_key <= p1_key;
            p2_probe <= p1_probe;
            p2_new_key <= p1_new_key;
            p2_last <= p1_last;
            p2_sh <= p1_tm1 >>> cfg_shift;
            p2_value <= p1_value;
            // P3
            p3_valid <= p2_valid;
            p3_key <= p2_key;
            p3_probe <= p2_probe;
            p3_new_key <= p2_new_key;
            p3_last <= p2_last;
            p3_k <= k_next;
            p3_value <= p2_value;

            // P4: the one stage that carries state from record to record
            d_valid <= 1'b0;
            d_square <= 1'b0;
            d_close <= 1'b0;
            d_final <= 1'b0;
            if (p3_valid) begin
                if (p3_new_key) begin
                    if (have_group) begin
                        close_group(1'b0);
                    end
                    have_group <= 1'b1;
                    cur_key <= p3_key;
                    next_idx <= p3_k;
                    first_k <= p3_k;
                    prev_def <= 1'b0;
                    carry_def <= !p3_probe;
                    carry <= p3_value;
                end else begin
                    if (p3_k > next_idx) begin
                        // points [next_idx, k) take the carried value
                        next_idx <= p3_k;
                        if (carry_def) begin
                            grid_val <= carry;
                            prev_def <= 1'b1;
                            if (prev_def) begin
                                d_valid <= 1'b1;
                                d_square <= 1'b1;
                                d_diff <= step;
                            end
                        end
                    end
                    if (!p3_probe) begin
                        carry <= p3_value;
                        carry_def <= 1'b1;
                        if (!carry_def) begin
                            first_k <= p3_k;
                        end
                    end
                end
                flush_pending <= p3_last;
            end else if (flush_pending) begin
                flush_pending <= 1'b0;
                close_group(1'b1);
            end

            // Q1: the square (DSP inputs registered in P4) and the closed-form count
            q1_valid <= d_valid;
            q1_square <= d_square;
            q1_close <= d_close;
            q1_final <= d_final;
            q1_key <= d_key;
            q1_count <= (d_has_first && (d_first_k <= {1'b0, cfg_last})) ? (cfg_last - d_first_k[31:0]) : 32'd0;
            q1_prod <= d_diff * d_diff;
            // Q2: the product's output register
            q2_valid <= q1_valid;
            q2_square <= q1_square;
            q2_close <= q1_close;
            q2_final <= q1_final;
            q2_key <= q1_key;
            q2_count <= q1_count;
            q2_prod <= q1_prod;
            // Q3: accumulate; a close queues the key's record and restarts
            if (q2_valid && !range_error) begin
                if (acc_overflow) begin
                    range_error <= 1'b1;
                end else if (q2_close) begin
                    acc <= '0;
                end else begin
                    acc <= acc_next;
                end
            end
            if (push) begin
                wr_ptr <= wr_ptr + 1'b1;
            end
            queued <= queued + (QW + 1)'(push) - (QW + 1)'(pop);
            reserved <= reserved + (QW + 1)'(reserve) - (QW + 1)'(pop);

            // emitter: r0 then r1 per queued record
            if (emit_start) begin
                output_valid <= 1'b1;
                output_data <= head[63:0];
                output_last <= 1'b0;
                emit_r1 <= 1'b1;
            end else if (pop) begin
                output_valid <= 1'b1;
                output_data <= head[127:64];
                output_last <= head[128];
                emit_r1 <= 1'b0;
                rd_ptr <= rd_ptr + 1'b1;
                record_count <= record_count + 64'd1;
            end

            // intake and close-out (last, so a close-out reset wins)
            case (state)
                S_W0: begin
                    if (input_fire) begin
                        if (input_last) begin
                            stream_error <= 1'b1;   // last on w0: a torn record
                            state <= S_CLOSE;
                        end else begin
                            r_key <= input_data[31:0];
                            r_probe <= input_data[32];   // rec_type bit0
                            r_new_key <= key_change;
                            have_key <= 1'b1;
                            last_key <= input_data[31:0];
                            state <= S_W1;
                        end
                    end
                end
                S_W1: begin
                    if (input_fire) begin
                        if (input_last) begin
                            stream_error <= 1'b1;
                            state <= S_CLOSE;
                        end else begin
                            r_time <= signed'(input_data);
                            state <= S_W2;
                        end
                    end
                end
                S_W2: begin
                    if (input_fire) begin
                        state <= input_last ? S_CLOSE : S_W0;
                    end
                end
                S_CLOSE: begin
                    if (!busy && !emit_r1 && !output_valid) begin
                        if (halt) begin
                            raise_status(1'b1, stream_error ? ERR_STREAM : ERR_RANGE);
                        end else if (queued == '0) begin
                            raise_status(1'b0, 8'd0);
                        end
                    end
                end
                S_STATUS: begin
                    if (status_fire) begin
                        reset_stream_state();
                    end
                end
                default: begin
                    reset_stream_state();
                end
            endcase
        end
    end

    // close the live key: resolve [next_idx, last] with the carried value and
    // send the key's record down the square pipeline
    task automatic close_group(input logic final_record);
        begin
            d_valid <= 1'b1;
            d_close <= 1'b1;
            d_final <= final_record;
            d_key <= cur_key;
            d_square <= carry_def && prev_def && (next_idx <= {1'b0, cfg_last});
            d_diff <= step;
            d_has_first <= carry_def;
            d_first_k <= first_k;
        end
    endtask

    task automatic raise_status(input logic error, input logic [7:0] code);
        begin
            status_valid <= 1'b1;
            status_error <= error;
            status_error_code <= code;
            state <= S_STATUS;
        end
    endtask

    // control only: the datapath registers are qualified by these valids and flags
    task automatic reset_stream_state;
        begin
            state <= S_W0;
            have_key <= 1'b0;
            reserved <= '0;
            stream_error <= 1'b0;
            range_error <= 1'b0;
            p1_valid <= 1'b0;
            p2_valid <= 1'b0;
            p3_valid <= 1'b0;
            have_group <= 1'b0;
            carry_def <= 1'b0;
            prev_def <= 1'b0;
            flush_pending <= 1'b0;
            d_valid <= 1'b0;
            d_square <= 1'b0;
            d_close <= 1'b0;
            d_final <= 1'b0;
            q1_valid <= 1'b0;
            q2_valid <= 1'b0;
            acc <= '0;
            wr_ptr <= '0;
            rd_ptr <= '0;
            queued <= '0;
            emit_r1 <= 1'b0;
            record_count <= 64'd0;
            output_valid <= 1'b0;
            output_data <= 64'd0;
            output_last <= 1'b0;
            status_valid <= 1'b0;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
        end
    endtask
endmodule

`default_nettype wire
