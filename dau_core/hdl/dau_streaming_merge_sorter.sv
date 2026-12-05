`default_nettype none

`include "types.svh"

// Streaming merge sorter: sorts a stream of 16-byte quad rows in RUNS of
// CAPACITY rows, one row in and one row out per cycle. The rows of a batch
// are cut, in arrival order, into runs of CAPACITY rows (the last one
// shorter); each run leaves sorted ascending by its signed key (field 0),
// equal keys in arrival order, and the runs leave in order. A batch of at
// most CAPACITY rows therefore leaves fully sorted. Matches
// dau_core.operators.sort_rows_in_runs.
//
// It is a cascade of log2(CAPACITY) merge stages. Stage i takes sorted runs
// of 2**i rows and merges them in pairs into runs of 2**(i+1): the runs go
// alternately into two FIFOs, and a merger takes the smaller head, the first
// FIFO's on a tie (its run arrived first, which is what keeps the sort
// stable). A row arrives as a run of one.
//
// A merger starts a pair when the second run's first row arrives, so the
// first FIFO holds its whole run until then, and while the pair merges the
// next pair's first run is already arriving behind it. The first FIFO is
// therefore two runs deep and the second one run deep, and no stage ever
// holds its input: the sorter takes a row every cycle whatever the order of
// the keys. In all it stores about three rows per row of CAPACITY.
//
// Every row carries two flags between stages: the last row of its run, and
// the last row of the batch. A batch can end on a run with no partner, or on
// a short run, so a stage that sees the batch end on a first run puts an
// EMPTY RUN (an entry with no row) in the second FIFO; the merger pairs the
// run with it and passes the rows through. A batch that ends on a PAD row
// has no row to carry the flag, so the PAD enters as an empty run. Where it
// is paired with a run of rows the end of the batch moves onto that run's
// last row; where every run already has its partner it travels the whole
// cascade and leaves as a PAD beat with output_last, as a wide-lane stage
// passes pads on. PAD rows ahead of that are dropped on the way in.
//
// There is no configuration and no error: the status stream is never raised.
module dau_streaming_merge_sorter #(
    parameter int CAPACITY = 1024,  // rows per sorted run: a power of two >= 2
    parameter int SLOTS = 1,        // quad rows per beat; one is all this core takes
    // The ELEMENT TYPE of the sort key, as encoded by types.svh. The row is
    // carried whole; only this lane, its lowest, is compared, and the merge
    // orders two's-complement magnitudes, so the type must be signed and
    // non-float. `DAU_TYPE_INT32 is 32.
    parameter int KEY_WIDTH = `DAU_TYPE_INT32
) (
    input  wire logic                 clk,
    input  wire logic                 rst,
    input  wire logic                 input_valid,
    output logic                      input_ready,
    input  wire logic [SLOTS*128-1:0] input_data,
    input  wire logic                 input_last,
    output logic                      output_valid,
    input  wire logic                 output_ready,
    output logic [SLOTS*128-1:0]      output_data,
    output logic                      output_last,
    output logic                      status_valid,
    input  wire logic                 status_ready,
    output logic                      status_error,
    output logic [7:0]                status_error_code,
    // rows emitted by the batch in progress, or by the last one finished
    output logic [63:0]               sorted_count
);
    localparam int ROW_BITS = 128;
    localparam int STAGES = $clog2(CAPACITY);
    // an entry: {no row, last of the batch, last of its run, the row}
    localparam int ENTRY_BITS = ROW_BITS + 3;
    localparam int RUN_LAST = ROW_BITS;
    localparam int BATCH_LAST = ROW_BITS + 1;
    localparam int EMPTY = ROW_BITS + 2;
    localparam logic [ROW_BITS-1:0] PAD_ROW = {ROW_BITS{1'b1}};
    localparam logic [ENTRY_BITS-1:0] EMPTY_RUN = {3'b111, {ROW_BITS{1'b0}}};
    localparam int KEY_BITS      = `DAU_TYPE_WIDTH(KEY_WIDTH);
    localparam int KEY_IS_FLOAT  = `DAU_TYPE_IS_FLOAT(KEY_WIDTH);
    localparam int KEY_IS_SIGNED = `DAU_TYPE_IS_SIGNED(KEY_WIDTH);

    if (CAPACITY < 2 || (CAPACITY & (CAPACITY - 1)) != 0) begin : g_capacity_check
        $error("CAPACITY must be a power of two >= 2");
    end
    if (SLOTS != 1) begin : g_slots_check
        $error("SLOTS must be 1: the merge takes one row per cycle");
    end
    if (KEY_BITS < 8 || KEY_BITS > 32 || (ROW_BITS % KEY_BITS) != 0) begin : g_key_width_check
        $error("KEY_WIDTH must divide 128 and lie in [8, 32]");
    end
    // A TYPE IS NOT A CAPABILITY: see dau_bitonic_sorter. A float would be
    // ordered by its exponent bits and an unsigned type by its high bit.
    if (KEY_IS_FLOAT != 0) begin : g_key_float_check
        $error("KEY_WIDTH must not name a floating-point type: this core orders two's-complement integers");
    end
    if (KEY_IS_SIGNED == 0) begin : g_key_signed_check
        $error("KEY_WIDTH must not name an unsigned type: this core orders two's-complement integers");
    end

    assign status_valid = 1'b0;
    assign status_error = 1'b0;
    assign status_error_code = 8'd0;
    wire unused_status_ready = status_ready;

    // the entries between stages: link[i] feeds stage i, link[STAGES] leaves
    logic                  link_valid [STAGES+1];
    logic                  link_ready [STAGES+1];
    logic [ENTRY_BITS-1:0] link_entry [STAGES+1];

    // One register on the way in. A PAD that does not end the batch is
    // dropped from it, so input_ready never depends on the data offered.
    logic                  held_valid;
    logic                  held_skip;
    logic [ENTRY_BITS-1:0] held_entry;
    wire held_leaves = held_skip || link_ready[0];
    assign input_ready = !held_valid || held_leaves;
    assign link_valid[0] = held_valid && !held_skip;
    assign link_entry[0] = held_entry;
    wire input_is_pad = (input_data == PAD_ROW);

    always_ff @(posedge clk) begin
        if (rst) begin
            held_valid <= 1'b0;
            held_skip <= 1'b0;
            held_entry <= '0;
        end else if (input_valid && input_ready) begin
            held_valid <= 1'b1;
            held_skip <= input_is_pad && !input_last;
            // a row is a run of one; a PAD that ends the batch is an empty run
            held_entry <= input_is_pad ? EMPTY_RUN : {1'b0, input_last, 1'b1, input_data};
        end else if (held_leaves) begin
            held_valid <= 1'b0;
        end
    end

    for (genvar stage = 0; stage < STAGES; stage++) begin : g_stage
        // One merge stage: runs of 2**stage rows in, merged in pairs, out.
        // Two FIFOs, [0] for the first run of a pair and [1] for the second.
        logic                  fifo_push [2];
        logic [ENTRY_BITS-1:0] fifo_push_data [2];
        logic                  fifo_full [2];
        logic                  fifo_valid [2];
        logic [ENTRY_BITS-1:0] fifo_head [2];
        logic                  fifo_pop [2];

        // which FIFO the run arriving now goes to
        logic to_second;
        wire in_run_last = link_entry[stage][RUN_LAST];
        wire in_batch_last = link_entry[stage][BATCH_LAST];
        // a batch that ends on a first run needs room for its empty partner
        assign link_ready[stage] = to_second ? !fifo_full[1] : (!fifo_full[0] && !(in_batch_last && fifo_full[1]));
        wire in_fire = link_valid[stage] && link_ready[stage];
        assign fifo_push[0] = in_fire && !to_second;
        assign fifo_push_data[0] = link_entry[stage];
        assign fifo_push[1] = in_fire && (to_second || in_batch_last);
        assign fifo_push_data[1] = to_second ? link_entry[stage] : EMPTY_RUN;

        always_ff @(posedge clk) begin
            if (rst) begin
                to_second <= 1'b0;
            end else if (in_fire && in_run_last) begin
                to_second <= in_batch_last ? 1'b0 : !to_second;
            end
        end

        for (genvar side = 0; side < 2; side++) begin : g_fifo
            // A FIFO whose head is visible before it is taken, over a memory
            // with a registered read: two registers at the head hold what
            // the memory returns a cycle after it is asked, so the head can
            // be taken every cycle. The first FIFO is two runs deep, the
            // second one.
            localparam int LOG2 = (side == 0) ? stage + 1 : (stage == 0 ? 1 : stage);
            localparam int DEPTH = 1 << LOG2;

            logic [ENTRY_BITS-1:0] mem [DEPTH];
            logic [LOG2:0]         write_at;
            logic [LOG2:0]         read_at;
            wire [LOG2:0] stored = write_at - read_at;
            assign fifo_full[side] = (stored == (LOG2+1)'(DEPTH));

            // what the memory returned this cycle, and the entry behind the head
            logic                  fetched_valid;
            logic [ENTRY_BITS-1:0] fetched;
            logic                  head_valid;
            logic [ENTRY_BITS-1:0] head_data;
            logic                  next_valid;
            logic [ENTRY_BITS-1:0] next_data;
            assign fifo_valid[side] = head_valid;
            assign fifo_head[side] = head_data;

            wire pop_fire = fifo_pop[side] && head_valid;
            wire push_fire = fifo_push[side] && !fifo_full[side];
            // entries at the head, behind it or on their way, once this
            // cycle's pop is out
            wire [1:0] held = 2'(head_valid) + 2'(next_valid) + 2'(fetched_valid) - 2'(pop_fire);
            wire fetch = (stored != '0) && (held < 2'd2);
            wire head_free = !head_valid || pop_fire;

            always_ff @(posedge clk) begin
                if (push_fire) begin
                    mem[write_at[LOG2-1:0]] <= fifo_push_data[side];
                end
                if (fetch) begin
                    fetched <= mem[read_at[LOG2-1:0]];
                end
            end

            always_ff @(posedge clk) begin
                if (rst) begin
                    write_at <= '0;
                    read_at <= '0;
                    fetched_valid <= 1'b0;
                    head_valid <= 1'b0;
                    next_valid <= 1'b0;
                    head_data <= '0;
                    next_data <= '0;
                end else begin
                    if (push_fire) write_at <= write_at + 1'b1;
                    if (fetch) read_at <= read_at + 1'b1;
                    fetched_valid <= fetch;
                    if (head_free) begin
                        if (next_valid) begin
                            head_valid <= 1'b1;
                            head_data <= next_data;
                            next_valid <= fetched_valid;
                            next_data <= fetched;
                        end else begin
                            head_valid <= fetched_valid;
                            head_data <= fetched;
                        end
                    end else if (fetched_valid) begin
                        next_valid <= 1'b1;
                        next_data <= fetched;
                    end
                end
            end
        end

        // the pair being merged: which of its runs are finished, and whether
        // the batch ends with it
        logic                  first_done;
        logic                  second_done;
        logic                  batch_ends;
        logic                  out_valid;
        logic [ENTRY_BITS-1:0] out_entry;
        assign link_valid[stage+1] = out_valid;
        assign link_entry[stage+1] = out_entry;

        wire can_emit = !out_valid || link_ready[stage+1];
        wire signed [KEY_BITS-1:0] first_key = signed'(fifo_head[0][KEY_BITS-1:0]);
        wire signed [KEY_BITS-1:0] second_key = signed'(fifo_head[1][KEY_BITS-1:0]);

        always_comb begin
            fifo_pop[0] = 1'b0;
            fifo_pop[1] = 1'b0;
            if (can_emit) begin
                if (!first_done && fifo_valid[0] && fifo_head[0][EMPTY]) begin
                    // an empty run is taken before any row of its pair
                    fifo_pop[0] = 1'b1;
                end else if (!second_done && fifo_valid[1] && fifo_head[1][EMPTY]) begin
                    fifo_pop[1] = 1'b1;
                end else if (!first_done && !second_done) begin
                    if (fifo_valid[0] && fifo_valid[1]) begin
                        // the first run's row on a tie: it arrived first
                        if (second_key < first_key) fifo_pop[1] = 1'b1;
                        else fifo_pop[0] = 1'b1;
                    end
                end else if (!first_done) begin
                    fifo_pop[0] = fifo_valid[0];
                end else begin
                    fifo_pop[1] = fifo_valid[1];
                end
            end
        end

        wire taking = fifo_pop[0] || fifo_pop[1];
        wire [ENTRY_BITS-1:0] taken = fifo_pop[0] ? fifo_head[0] : fifo_head[1];
        wire first_done_next = first_done || (fifo_pop[0] && fifo_head[0][RUN_LAST]);
        wire second_done_next = second_done || (fifo_pop[1] && fifo_head[1][RUN_LAST]);
        wire pair_done = taking && first_done_next && second_done_next;
        wire batch_ends_next = batch_ends || (taking && taken[BATCH_LAST]);

        always_ff @(posedge clk) begin
            if (rst) begin
                first_done <= 1'b0;
                second_done <= 1'b0;
                batch_ends <= 1'b0;
                out_valid <= 1'b0;
                out_entry <= '0;
            end else begin
                if (out_valid && link_ready[stage+1]) begin
                    out_valid <= 1'b0;
                end
                if (taking) begin
                    if (!taken[EMPTY]) begin
                        out_valid <= 1'b1;
                        out_entry <= {1'b0, pair_done && batch_ends_next, pair_done, taken[ROW_BITS-1:0]};
                    end else if (pair_done) begin
                        // two empty runs: the batch ended on a PAD with every
                        // run paired, so its end goes on by itself
                        out_valid <= 1'b1;
                        out_entry <= EMPTY_RUN;
                    end
                    first_done <= pair_done ? 1'b0 : first_done_next;
                    second_done <= pair_done ? 1'b0 : second_done_next;
                    batch_ends <= pair_done ? 1'b0 : batch_ends_next;
                end
            end
        end
    end

    assign output_valid = link_valid[STAGES];
    assign link_ready[STAGES] = output_ready;
    assign output_data = link_entry[STAGES][EMPTY] ? PAD_ROW : link_entry[STAGES][ROW_BITS-1:0];
    assign output_last = link_entry[STAGES][BATCH_LAST];

    // the count restarts at the first row of the batch after one that ended
    logic count_closed;
    always_ff @(posedge clk) begin
        if (rst) begin
            sorted_count <= 64'd0;
            count_closed <= 1'b0;
        end else if (output_valid && output_ready) begin
            if (!link_entry[STAGES][EMPTY]) begin
                sorted_count <= count_closed ? 64'd1 : sorted_count + 64'd1;
            end else if (count_closed) begin
                sorted_count <= 64'd0;
            end
            count_closed <= link_entry[STAGES][BATCH_LAST];
        end
    end
endmodule

`default_nettype wire
