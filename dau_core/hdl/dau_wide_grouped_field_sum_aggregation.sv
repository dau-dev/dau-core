`default_nettype none

`include "types.svh"

// Wide-lane ordered grouped field sums: SLOTS whole 16-byte quad rows per
// beat, one beat per cycle. A slot is one row {v2, v1, v0, key} (field i at
// bits [FIELD_BITS*i +: FIELD_BITS]); the reserved ALL-ONES 128-bit row is
// the PAD, which is neither a row nor a group boundary.
//
// Groups are those of dau_grouped_field_sum_aggregation over the rows in
// beat order, slot 0 first: consecutive rows with equal signed keys form a
// group, which closes when the key changes or the batch ends. A key that
// reappears after other keys opens a new group. The record is the same,
// word for word: the group key sign-extended to 64 bits, one INT64 sum per
// cfg_field_mask-selected field (ascending field), then the row count.
//
// Only the groups that pass one test are emitted. The test compares the
// group's sum of field cfg_keep_field (any of the four, in the mask or not),
// or its row count when cfg_keep_field is 4, with the signed cfg_keep_constant
// under the dau_predicate_pkg opcode cfg_keep_op. cfg_keep_op 0 keeps every
// group. dau_core.operators.kept_grouped_field_sum_rows is the golden.
//
// A beat costs one cycle, and each kept group costs the cycles its record
// takes to leave (a cycle a word), during which no beat is accepted. Where few groups pass
// the core sustains SLOTS rows per cycle; where every group passes the rate
// is the record stream's.
//
// The kept records form one record stream: output_last is set on the count
// word of the last KEPT group, so the newest kept record waits until the
// next one arrives or the batch ends. A batch that keeps no group (or whose
// rows are all pads) emits no record and closes out successfully.
// group_count reports the records emitted by the last completed batch.
//
// A batch emits at most MAX_GROUPS records, which is what lets a host size
// the memory the records are written to before the job runs. A group that
// passes the test after MAX_GROUPS others invalidates the batch: the rest of
// it is drained and ERR_CAPACITY reported, and the records already emitted
// must be discarded.
//
// The configuration latches at the first beat. A zero mask, a
// cfg_keep_field above 4 or a cfg_keep_op of 7 is an unconfigured core: the
// batch is drained and ERR_CONFIG reported.
//
// How a beat is worked, one stage per cycle:
//   1. the beat is registered
//   2. each row is compared with the row before it (in the beat, or the last
//      row of an earlier beat): it starts a group, and closes the one before
//   3. a segmented prefix sum gives, for every slot, the sums of its group's
//      rows so far in this beat
//   4. the group carried in from earlier beats takes this beat's share; a
//      group closed in this beat gets its total
//   5. each closed group is tested
// and the kept ones are then taken out in slot order.
module dau_wide_grouped_field_sum_aggregation #(
    parameter int SLOTS = 4,  // quad rows per beat: 1, 2, 4, or 8
    parameter int MAX_GROUPS = 1024,  // the most records one batch may emit
    // The ELEMENT TYPE of one field, as encoded by types.svh. A slot stays a
    // 128-bit row (the wide lane's transport unit, and what the PAD is a
    // value of), and field i is its i-th FIELD_BITS lane. The sums are INT64
    // and the key word 64 bits whatever the element is, so the type may
    // narrow but not widen. `DAU_TYPE_INT32 is 32 and is the four-field slot.
    parameter int FIELD_WIDTH = `DAU_TYPE_INT32
) (
    input  wire logic                 clk,
    input  wire logic                 rst,
    input  wire logic [3:0]           cfg_field_mask,
    input  wire logic [2:0]           cfg_keep_field,
    input  wire logic [2:0]           cfg_keep_op,
    input  wire logic [63:0]          cfg_keep_constant,
    input  wire logic                 input_valid,
    output logic                      input_ready,
    input  wire logic [SLOTS*128-1:0] input_data,
    input  wire logic                 input_last,
    output logic                      output_valid,
    input  wire logic                 output_ready,
    output logic [63:0]               output_data,
    output logic                      output_last,
    output logic                      status_valid,
    input  wire logic                 status_ready,
    output logic                      status_error,
    output logic [7:0]                status_error_code,
    output logic [63:0]               group_count
);
    import dau_predicate_pkg::*;

    localparam logic [7:0] ERR_CONFIG = 8'd1;
    localparam logic [7:0] ERR_CAPACITY = 8'd3;

    localparam int ROW_BITS = 128;  // one slot, the wide lane's transport unit
    localparam int FIELDS   = 4;
    localparam int FIELD_BITS      = `DAU_TYPE_WIDTH(FIELD_WIDTH);
    localparam int FIELD_IS_FLOAT  = `DAU_TYPE_IS_FLOAT(FIELD_WIDTH);
    localparam int FIELD_IS_SIGNED = `DAU_TYPE_IS_SIGNED(FIELD_WIDTH);
    localparam int LEVELS = $clog2(SLOTS);       // prefix-sum levels
    localparam int SUM_BITS = FIELD_BITS + 3;    // a beat's share: up to 8 fields
    localparam int COUNT_BITS = 4;               // a beat's share: up to 8 rows
    localparam logic [2:0] KEEP_COUNT = 3'd4;    // cfg_keep_field: test the row count

    if (!(SLOTS == 1 || SLOTS == 2 || SLOTS == 4 || SLOTS == 8)) begin : g_bad_slots
        $error("SLOTS must be 1, 2, 4, or 8");
    end
    if (MAX_GROUPS < 1) begin : g_bad_max_groups
        $error("MAX_GROUPS must be at least 1");
    end
    // the record bounds the element from above: a sum word is 64 bits
    if (FIELD_BITS < 8 || FIELD_BITS > 32 || (ROW_BITS % FIELD_BITS) != 0) begin : g_field_width_check
        $error("FIELD_WIDTH must divide 128 and lie in [8, 32]");
    end
    // A TYPE IS NOT A CAPABILITY: see dau_grouped_field_sum_aggregation. A
    // float would have its exponent bits added as magnitude and an unsigned
    // type would read every high-bit-set value as negative.
    if (FIELD_IS_FLOAT != 0) begin : g_field_float_check
        $error("FIELD_WIDTH must not name a floating-point type: this core sums two's-complement integers");
    end
    if (FIELD_IS_SIGNED == 0) begin : g_field_signed_check
        $error("FIELD_WIDTH must not name an unsigned type: this core sign-extends into a signed accumulator");
    end

    typedef enum logic [2:0] {
        STATE_RUN,      // accept beats; take kept groups out as they appear
        STATE_EMIT,     // stream the waiting record
        STATE_FINAL,    // the batch has ended: close the last group
        STATE_CLOSE,    // the last word has left: raise the close-out
        STATE_DISCARD,  // the batch is invalid: consume it to input_last
        STATE_STATUS    // hold the close-out until accepted
    } state_t;

    state_t state;
    state_t emit_return;

    logic        batch_open;
    logic [3:0]  active_mask;
    logic [2:0]  active_keep_field;
    logic [2:0]  active_keep_op;
    logic signed [63:0] active_keep_constant;
    // the batch's last beat has been accepted
    logic        closing;

    // the group still open after the beats worked so far: its key as of
    // stage 2, its sums and row count as of stage 4
    logic                         group_open;
    logic signed [FIELD_BITS-1:0] group_key;
    logic signed [63:0]           group_sum [FIELDS];
    logic [63:0]                  group_rows;

    // stage 1: the beat
    logic                         s1_valid;
    logic [SLOTS-1:0]             s1_row;
    logic signed [FIELD_BITS-1:0] s1_field [SLOTS][FIELDS];

    // stage 2: which rows start a group, and which close the one before
    logic                         s2_valid;
    logic [SLOTS-1:0]             s2_row;
    logic [SLOTS-1:0]             s2_start;
    logic [SLOTS-1:0]             s2_close;
    logic signed [FIELD_BITS-1:0] s2_closed_key [SLOTS];
    logic signed [FIELD_BITS-1:0] s2_field [SLOTS][FIELDS];

    // stage 3: for each slot, the sums of its group's rows BEFORE it in this
    // beat (what a group closed at that slot gained here), and whether that
    // group started in this beat; and the same for the group left open
    logic                         s3_valid;
    logic [SLOTS-1:0]             s3_close;
    logic signed [FIELD_BITS-1:0] s3_closed_key [SLOTS];
    logic [SLOTS-1:0]             s3_local;
    logic signed [SUM_BITS-1:0]   s3_sum  [SLOTS][FIELDS];
    logic [COUNT_BITS-1:0]        s3_rows [SLOTS];
    logic                         s3_tail_local;
    logic signed [SUM_BITS-1:0]   s3_tail_sum [FIELDS];
    logic [COUNT_BITS-1:0]        s3_tail_rows;

    // stage 4: the closed groups. At most one of them was carried in from an
    // earlier beat, and only that one needs the 64-bit totals
    logic                         s4_valid;
    logic [SLOTS-1:0]             s4_close;
    logic signed [FIELD_BITS-1:0] s4_closed_key [SLOTS];
    logic [SLOTS-1:0]             s4_local;
    logic signed [SUM_BITS-1:0]   s4_sum  [SLOTS][FIELDS];
    logic [COUNT_BITS-1:0]        s4_rows [SLOTS];
    logic signed [63:0]           s4_carried_sum [FIELDS];
    logic [63:0]                  s4_carried_rows;

    // stage 5: the closed groups that passed the test and still wait
    logic [SLOTS-1:0]             s5_pending;
    logic signed [FIELD_BITS-1:0] s5_closed_key [SLOTS];
    logic [SLOTS-1:0]             s5_local;
    logic signed [SUM_BITS-1:0]   s5_sum  [SLOTS][FIELDS];
    logic [COUNT_BITS-1:0]        s5_rows [SLOTS];
    logic signed [63:0]           s5_carried_sum [FIELDS];
    logic [63:0]                  s5_carried_rows;

    // the newest kept record, waiting to learn whether it is the last
    logic                         held_valid;
    logic signed [FIELD_BITS-1:0] held_key;
    logic signed [63:0]           held_sum [FIELDS];
    logic [63:0]                  held_rows;
    logic [2:0]                   emit_word;  // 0 = key, 1-4 = field sums, 5 = count
    logic                         emit_last;
    logic                         final_taken;
    logic [63:0]                  kept_groups;
    logic                         full;
    logic [7:0]                   discard_code;

    logic input_fire;
    logic output_fire;
    logic status_fire;
    logic advance;
    logic first_beat;
    logic bad_config;

    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    assign status_fire = status_valid && status_ready;
    // the pipeline moves unless a kept group waits at its end
    assign advance = (state == STATE_RUN) && (s5_pending == '0);
    assign input_ready = ((advance && !closing) || state == STATE_DISCARD) && !status_valid;
    assign first_beat = !batch_open;
    assign bad_config = (cfg_field_mask == 4'd0) || (cfg_keep_field > KEEP_COUNT) || (cfg_keep_op == 3'd7);
    assign full = kept_groups == 64'(MAX_GROUPS);

    // stage 2: the row before each row, and whether the key changed
    logic [SLOTS-1:0]             in_row;
    logic [SLOTS-1:0]             start_next;
    logic [SLOTS-1:0]             close_next;
    logic signed [FIELD_BITS-1:0] closed_key_next [SLOTS];
    logic                         open_next;
    logic signed [FIELD_BITS-1:0] key_next;
    always_comb begin
        open_next = group_open;
        key_next = group_key;
        for (int slot = 0; slot < SLOTS; slot++) begin
            logic preceded;
            logic differs;
            // compare with every earlier slot and pick the nearest real row,
            // so the depth does not grow with SLOTS
            preceded = group_open;
            differs = s1_field[slot][0] != group_key;
            closed_key_next[slot] = group_key;
            for (int earlier = 0; earlier < slot; earlier++) begin
                if (s1_row[earlier]) begin
                    preceded = 1'b1;
                    differs = s1_field[slot][0] != s1_field[earlier][0];
                    closed_key_next[slot] = s1_field[earlier][0];
                end
            end
            start_next[slot] = s1_row[slot] && (!preceded || differs);
            close_next[slot] = s1_row[slot] && preceded && differs;
            if (s1_row[slot]) begin
                open_next = 1'b1;
                key_next = s1_field[slot][0];
            end
        end
    end

    // stage 3: a segmented prefix sum. An element is (starts a group, sums,
    // rows); joining a run of slots with the run after it keeps the later
    // run's sums if a group starts in it and adds the two otherwise
    logic                       scan_local [LEVELS+1][SLOTS];
    logic signed [SUM_BITS-1:0] scan_sum   [LEVELS+1][SLOTS][FIELDS];
    logic [COUNT_BITS-1:0]      scan_rows  [LEVELS+1][SLOTS];
    always_comb begin
        for (int slot = 0; slot < SLOTS; slot++) begin
            scan_local[0][slot] = s2_start[slot];
            scan_rows[0][slot] = COUNT_BITS'(s2_row[slot]);
            for (int field = 0; field < FIELDS; field++) begin
                scan_sum[0][slot][field] = SUM_BITS'(s2_field[slot][field]);
            end
        end
        for (int level = 0; level < LEVELS; level++) begin
            for (int slot = 0; slot < SLOTS; slot++) begin
                if (slot >= (1 << level)) begin
                    scan_local[level+1][slot] = scan_local[level][slot] || scan_local[level][slot - (1 << level)];
                    scan_rows[level+1][slot] = scan_local[level][slot]
                        ? scan_rows[level][slot]
                        : scan_rows[level][slot] + scan_rows[level][slot - (1 << level)];
                    for (int field = 0; field < FIELDS; field++) begin
                        scan_sum[level+1][slot][field] = scan_local[level][slot]
                            ? scan_sum[level][slot][field]
                            : scan_sum[level][slot][field] + scan_sum[level][slot - (1 << level)][field];
                    end
                end else begin
                    scan_local[level+1][slot] = scan_local[level][slot];
                    scan_rows[level+1][slot] = scan_rows[level][slot];
                    for (int field = 0; field < FIELDS; field++) begin
                        scan_sum[level+1][slot][field] = scan_sum[level][slot][field];
                    end
                end
            end
        end
    end

    // stage 4: the one group closed here that was carried in
    logic signed [SUM_BITS-1:0] carried_share [FIELDS];
    logic [COUNT_BITS-1:0]      carried_share_rows;
    always_comb begin
        carried_share_rows = '0;
        for (int field = 0; field < FIELDS; field++) carried_share[field] = '0;
        for (int slot = 0; slot < SLOTS; slot++) begin
            if (s3_close[slot] && !s3_local[slot]) begin
                carried_share_rows = carried_share_rows | s3_rows[slot];
                for (int field = 0; field < FIELDS; field++) begin
                    carried_share[field] = carried_share[field] | s3_sum[slot][field];
                end
            end
        end
    end

    // stage 5: the test
    function automatic logic keeps(input logic signed [63:0] value);
        keeps = (active_keep_op == 3'd0) || predicate_compare(active_keep_op, value, active_keep_constant);
    endfunction

    logic [SLOTS-1:0] keep_next;
    always_comb begin
        for (int slot = 0; slot < SLOTS; slot++) begin
            logic signed [63:0] tested;
            if (active_keep_field == KEEP_COUNT) begin
                tested = s4_local[slot] ? 64'(s4_rows[slot]) : signed'(s4_carried_rows);
            end else begin
                tested = s4_local[slot]
                    ? 64'(s4_sum[slot][active_keep_field[1:0]])
                    : s4_carried_sum[active_keep_field[1:0]];
            end
            keep_next[slot] = s4_close[slot] && keeps(tested);
        end
    end

    // the first kept group still waiting, in slot order
    logic [SLOTS-1:0]             pick;
    logic signed [FIELD_BITS-1:0] picked_key;
    logic signed [63:0]           picked_sum [FIELDS];
    logic [63:0]                  picked_rows;
    always_comb begin
        pick = s5_pending & (~s5_pending + 1'b1);
        picked_key = '0;
        picked_rows = '0;
        for (int field = 0; field < FIELDS; field++) picked_sum[field] = '0;
        for (int slot = 0; slot < SLOTS; slot++) begin
            if (pick[slot]) begin
                picked_key = s5_closed_key[slot];
                picked_rows = s5_local[slot] ? 64'(s5_rows[slot]) : s5_carried_rows;
                for (int field = 0; field < FIELDS; field++) begin
                    picked_sum[field] = s5_local[slot] ? 64'(s5_sum[slot][field]) : s5_carried_sum[field];
                end
            end
        end
    end

    // the group left open when the batch ends. Its test is registered: the
    // open group's totals last change at stage 4, and STATE_FINAL begins only
    // after stage 4 has emptied, so the registered result is the final
    // group's. Evaluated in the cycle it is used, the select of the tested
    // total, the 64-bit compare and the enables of every register a kept or
    // refused final group writes made one path.
    logic final_passes;
    logic final_keep;
    always_ff @(posedge clk) begin
        final_passes <= keeps((active_keep_field == KEEP_COUNT) ? signed'(group_rows) : group_sum[active_keep_field[1:0]]);
    end
    assign final_keep = group_open && !final_taken && final_passes;

    always_ff @(posedge clk) begin
        if (rst) begin
            reset_state();
        end else begin
            if (output_fire) begin
                output_valid <= 1'b0;
            end
            if (advance) begin
                // stage 1
                s1_valid <= 1'b0;
                if (input_fire && !(first_beat && bad_config)) begin
                    s1_valid <= 1'b1;
                    for (int slot = 0; slot < SLOTS; slot++) begin
                        s1_row[slot] <= input_data[ROW_BITS*slot +: ROW_BITS] != {ROW_BITS{1'b1}};
                        for (int field = 0; field < FIELDS; field++) begin
                            s1_field[slot][field] <= signed'(input_data[ROW_BITS*slot + FIELD_BITS*field +: FIELD_BITS]);
                        end
                    end
                end
                // stage 2
                s2_valid <= s1_valid;
                if (s1_valid) begin
                    s2_row <= s1_row;
                    s2_start <= start_next;
                    s2_close <= close_next;
                    group_open <= open_next;
                    group_key <= key_next;
                    for (int slot = 0; slot < SLOTS; slot++) begin
                        s2_closed_key[slot] <= closed_key_next[slot];
                        for (int field = 0; field < FIELDS; field++) begin
                            // a pad adds nothing
                            s2_field[slot][field] <= s1_row[slot] ? s1_field[slot][field] : '0;
                        end
                    end
                end
                // stage 3
                s3_valid <= s2_valid;
                if (s2_valid) begin
                    s3_close <= s2_close;
                    s3_tail_local <= scan_local[LEVELS][SLOTS-1];
                    s3_tail_rows <= scan_rows[LEVELS][SLOTS-1];
                    for (int field = 0; field < FIELDS; field++) begin
                        s3_tail_sum[field] <= scan_sum[LEVELS][SLOTS-1][field];
                    end
                    for (int slot = 0; slot < SLOTS; slot++) begin
                        s3_closed_key[slot] <= s2_closed_key[slot];
                        if (slot == 0) begin
                            s3_local[slot] <= 1'b0;
                            s3_rows[slot] <= '0;
                            for (int field = 0; field < FIELDS; field++) s3_sum[slot][field] <= '0;
                        end else begin
                            s3_local[slot] <= scan_local[LEVELS][slot-1];
                            s3_rows[slot] <= scan_rows[LEVELS][slot-1];
                            for (int field = 0; field < FIELDS; field++) begin
                                s3_sum[slot][field] <= scan_sum[LEVELS][slot-1][field];
                            end
                        end
                    end
                end
                // stage 4
                s4_valid <= s3_valid;
                if (s3_valid) begin
                    s4_close <= s3_close;
                    s4_local <= s3_local;
                    s4_carried_rows <= group_rows + 64'(carried_share_rows);
                    group_rows <= (s3_tail_local ? 64'd0 : group_rows) + 64'(s3_tail_rows);
                    for (int field = 0; field < FIELDS; field++) begin
                        s4_carried_sum[field] <= group_sum[field] + 64'(carried_share[field]);
                        group_sum[field] <= (s3_tail_local ? 64'sd0 : group_sum[field]) + 64'(s3_tail_sum[field]);
                    end
                    for (int slot = 0; slot < SLOTS; slot++) begin
                        s4_closed_key[slot] <= s3_closed_key[slot];
                        s4_rows[slot] <= s3_rows[slot];
                        for (int field = 0; field < FIELDS; field++) s4_sum[slot][field] <= s3_sum[slot][field];
                    end
                end
                // stage 5
                if (s4_valid) begin
                    s5_pending <= keep_next;
                    s5_local <= s4_local;
                    s5_carried_rows <= s4_carried_rows;
                    for (int field = 0; field < FIELDS; field++) s5_carried_sum[field] <= s4_carried_sum[field];
                    for (int slot = 0; slot < SLOTS; slot++) begin
                        s5_closed_key[slot] <= s4_closed_key[slot];
                        s5_rows[slot] <= s4_rows[slot];
                        for (int field = 0; field < FIELDS; field++) s5_sum[slot][field] <= s4_sum[slot][field];
                    end
                end
            end
            case (state)
                STATE_RUN: begin
                    if (input_fire) begin
                        if (first_beat) begin
                            batch_open <= 1'b1;
                            active_mask <= cfg_field_mask;
                            active_keep_field <= cfg_keep_field;
                            active_keep_op <= cfg_keep_op;
                            active_keep_constant <= signed'(cfg_keep_constant);
                        end
                        if (first_beat && bad_config) begin
                            if (input_last) begin
                                raise_error(ERR_CONFIG);
                            end else begin
                                discard_code <= ERR_CONFIG;
                                state <= STATE_DISCARD;
                            end
                        end else begin
                            closing <= input_last;
                        end
                    end
                    if (s5_pending != '0) begin
                        if (full) begin
                            // one group too many: no beat is taken while a
                            // kept group waits, so the batch's end is known
                            if (closing) begin
                                raise_error(ERR_CAPACITY);
                            end else begin
                                discard_code <= ERR_CAPACITY;
                                state <= STATE_DISCARD;
                            end
                        end else if (held_valid) begin
                            // the waiting record is not the last: send it on
                            start_emit(1'b0, STATE_RUN);
                        end else begin
                            hold(picked_key, picked_sum, picked_rows);
                            s5_pending <= s5_pending & ~pick;
                        end
                    end else if (closing && !s1_valid && !s2_valid && !s3_valid && !s4_valid) begin
                        state <= STATE_FINAL;
                    end
                end
                STATE_EMIT: begin
                    if (!output_valid || output_ready) begin
                        if (emit_word == 3'd0) begin
                            output_valid <= 1'b1;
                            output_data <= 64'(held_key);
                            output_last <= 1'b0;
                            emit_word <= word_after(3'd0);
                        end else if (emit_word < 3'd5) begin
                            output_valid <= 1'b1;
                            output_data <= unsigned'(held_sum[emit_word[1:0] - 2'd1]);
                            output_last <= 1'b0;
                            emit_word <= word_after(emit_word);
                        end else begin
                            output_valid <= 1'b1;
                            output_data <= held_rows;
                            output_last <= emit_last;
                            held_valid <= 1'b0;
                            state <= emit_return;
                        end
                    end
                end
                STATE_FINAL: begin
                    if (final_keep && full) begin
                        raise_error(ERR_CAPACITY);
                    end else if (final_keep) begin
                        if (held_valid) begin
                            start_emit(1'b0, STATE_FINAL);
                        end else begin
                            hold(group_key, group_sum, group_rows);
                            final_taken <= 1'b1;
                        end
                    end else if (held_valid) begin
                        start_emit(1'b1, STATE_CLOSE);
                    end else begin
                        state <= STATE_CLOSE;
                    end
                end
                STATE_CLOSE: begin
                    // success close-out only after the last word is accepted
                    // (the record writer waits on a consumed status)
                    if (!output_valid || output_ready) begin
                        group_count <= kept_groups;
                        status_valid <= 1'b1;
                        status_error <= 1'b0;
                        status_error_code <= 8'd0;
                        state <= STATE_STATUS;
                    end
                end
                STATE_DISCARD: begin
                    if (input_fire && input_last) begin
                        raise_error(discard_code);
                    end
                end
                STATE_STATUS: begin
                    if (status_fire) begin
                        reset_stream_state();
                    end
                end
                default: reset_state();
            endcase
        end
    end

    // the next word of the record after `word`: the next field sum the mask
    // selects, or the count. A sum the mask leaves out costs no cycle
    function automatic logic [2:0] word_after(input logic [2:0] word);
        word_after = 3'd5;
        for (int field = FIELDS - 1; field >= 0; field--) begin
            if (active_mask[field] && 3'(field + 1) > word) word_after = 3'(field + 1);
        end
    endfunction

    task automatic hold(
        input logic signed [FIELD_BITS-1:0] key,
        input logic signed [63:0] sums [FIELDS],
        input logic [63:0] rows
    );
        begin
            held_valid <= 1'b1;
            held_key <= key;
            held_rows <= rows;
            for (int field = 0; field < FIELDS; field++) held_sum[field] <= sums[field];
            kept_groups <= kept_groups + 64'd1;
        end
    endtask

    task automatic start_emit(input logic last, input state_t back);
        begin
            emit_word <= 3'd0;
            emit_last <= last;
            emit_return <= back;
            state <= STATE_EMIT;
        end
    endtask

    task automatic raise_error(input logic [7:0] code);
        begin
            reset_stream_state();
            group_count <= 64'd0;
            status_valid <= 1'b1;
            status_error <= 1'b1;
            status_error_code <= code;
            state <= STATE_STATUS;
        end
    endtask

    task automatic reset_stream_state;
        begin
            state <= STATE_RUN;
            emit_return <= STATE_RUN;
            batch_open <= 1'b0;
            closing <= 1'b0;
            group_open <= 1'b0;
            group_rows <= 64'd0;
            for (int field = 0; field < FIELDS; field++) group_sum[field] <= 64'sd0;
            s1_valid <= 1'b0;
            s2_valid <= 1'b0;
            s3_valid <= 1'b0;
            s4_valid <= 1'b0;
            s5_pending <= '0;
            held_valid <= 1'b0;
            emit_word <= 3'd0;
            emit_last <= 1'b0;
            final_taken <= 1'b0;
            kept_groups <= 64'd0;
            output_valid <= 1'b0;
            output_last <= 1'b0;
            status_valid <= 1'b0;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
        end
    endtask

    task automatic reset_state;
        begin
            reset_stream_state();
            active_mask <= 4'd0;
            active_keep_field <= 3'd0;
            active_keep_op <= 3'd0;
            active_keep_constant <= 64'sd0;
            discard_code <= ERR_CONFIG;
            group_key <= '0;
            output_data <= 64'd0;
            group_count <= 64'd0;
        end
    endtask
endmodule

`default_nettype wire
