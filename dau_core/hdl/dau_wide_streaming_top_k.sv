`default_nettype none

`include "types.svh"

// Wide-lane streaming top-k (ORDER BY <key> DESC LIMIT K): SLOTS whole
// 16-byte quad rows per beat, one beat per cycle, in front of the size-K
// systolic sorted array of dau_streaming_top_k. A slot carries one row
// {v2, v1, v0, key} (field i at bits [FIELD_BITS*i +: FIELD_BITS]); the
// reserved ALL-ONES 128-bit row is the PAD and is never ranked.
//
// Semantics are dau_core.operators.streaming_top_k over the rows in beat
// order, slot 0 first: the K rows with the largest signed key, equal keys
// in arrival order (earliest wins), drained key-descending as two 64-bit
// words per row (w0 = {v0, key}, w1 = {v2, v1}) -- the record the 64-bit
// core emits, word for word.
//
// The array takes one row per cycle, and almost no row needs it. Once the
// array is full a row is kept only if its key is strictly greater than the
// smallest key held, so each slot is compared against that key as the beat
// arrives and only the slots that pass (the CANDIDATES) wait for the array.
// A beat with no candidate costs one cycle whatever SLOTS is; a beat with c
// candidates costs c. Over keys in no particular order the candidates are
// about K * ln(rows / K) of all the rows, so the core sustains SLOTS rows
// per cycle. Keys that arrive ascending make every row a candidate and the
// rate is the array's, one row per cycle.
//
// The comparison reads the array as it stood before the candidates still
// waiting were inserted, so it can pass a row the array then turns away
// (the smallest key held only rises, and a full array stays full). It never
// turns away a row the array would keep: the array makes the decision, the
// comparison only spares it rows that cannot matter.
//
// K is compile-time, as in the 64-bit core, bounded to [1, 128] by an
// elaboration guard. A beat is whole rows, so the 64-bit core's torn-row
// ERR_STREAM has no equivalent here.
module dau_wide_streaming_top_k #(
    parameter int K = 8,
    parameter int SLOTS = 4,  // quad rows per beat: 1, 2, 4, or 8
    // The ELEMENT TYPE of one field, as encoded by types.svh. A slot stays a
    // 128-bit row (the wide lane's transport unit, and what the PAD is a
    // value of), and field i is its i-th FIELD_BITS lane; the drained record
    // packs two lanes per 64-bit word as the 64-bit core does. The array
    // ORDERS two's-complement magnitudes, so the type must be signed and
    // non-float. `DAU_TYPE_INT32 is 32 and reproduces the four-field slot.
    parameter int FIELD_WIDTH = `DAU_TYPE_INT32
) (
    input  wire logic                 clk,
    input  wire logic                 rst,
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
    output logic [63:0]               top_count
);
    localparam int ROW_BITS = 128;  // one slot, the wide lane's transport unit
    localparam int CW = $clog2(K + 1);
    localparam int FIELD_BITS      = `DAU_TYPE_WIDTH(FIELD_WIDTH);
    localparam int FIELD_IS_FLOAT  = `DAU_TYPE_IS_FLOAT(FIELD_WIDTH);
    localparam int FIELD_IS_SIGNED = `DAU_TYPE_IS_SIGNED(FIELD_WIDTH);

    if (K < 1 || K > 128) begin : g_param_check
        $error("K must be in [1, 128]");
    end
    if (!(SLOTS == 1 || SLOTS == 2 || SLOTS == 4 || SLOTS == 8)) begin : g_bad_slots
        $error("SLOTS must be 1, 2, 4, or 8");
    end
    // two lanes pack each 64-bit record word, so the pair must fit it and
    // divide it evenly
    if (FIELD_BITS < 8 || FIELD_BITS > 32 || (64 % FIELD_BITS) != 0) begin : g_field_width_check
        $error("FIELD_WIDTH must divide 64 and lie in [8, 32]");
    end
    // A TYPE IS NOT A CAPABILITY: see dau_streaming_top_k. A float would be
    // ranked by its exponent bits and an unsigned type by its high bit.
    if (FIELD_IS_FLOAT != 0) begin : g_field_float_check
        $error("FIELD_WIDTH must not name a floating-point type: this core orders two's-complement integers");
    end
    if (FIELD_IS_SIGNED == 0) begin : g_field_signed_check
        $error("FIELD_WIDTH must not name an unsigned type: this core orders two's-complement integers");
    end

    typedef enum logic [2:0] {
        STATE_INGEST,
        STATE_DRAIN_INIT,
        STATE_DRAIN_LOW,
        STATE_DRAIN_HIGH,
        STATE_STATUS
    } state_t;

    state_t state;

    logic                         cell_valid [K];
    logic signed [FIELD_BITS-1:0] cell_key   [K];
    logic signed [FIELD_BITS-1:0] cell_v0    [K];
    logic signed [FIELD_BITS-1:0] cell_v1    [K];
    logic signed [FIELD_BITS-1:0] cell_v2    [K];
    logic [CW-1:0]                fill;  // number of retained rows (0..K)
    logic [CW-1:0]                rem;   // rows left to drain

    // the beat being worked through: its rows, and which of them still wait
    // for the array
    logic [ROW_BITS-1:0] beat_row [SLOTS];
    logic [SLOTS-1:0]    pending;
    // the batch's last beat has been accepted
    logic                closing;

    // the candidate on its way into the array
    logic                         insert_valid;
    logic signed [FIELD_BITS-1:0] insert_key;
    logic signed [FIELD_BITS-1:0] insert_v0;
    logic signed [FIELD_BITS-1:0] insert_v1;
    logic signed [FIELD_BITS-1:0] insert_v2;

    logic input_fire;
    logic output_fire;
    logic status_fire;

    // which arriving slots the array could keep: a real row, and either room
    // in the array or a key above the smallest one held
    logic [SLOTS-1:0] candidate;
    always_comb begin
        for (int slot = 0; slot < SLOTS; slot++) begin
            candidate[slot] = (input_data[ROW_BITS*slot +: ROW_BITS] != {ROW_BITS{1'b1}})
                && (!cell_valid[K-1] || (signed'(input_data[ROW_BITS*slot +: FIELD_BITS]) > cell_key[K-1]));
        end
    end

    // the first row of the beat still waiting, in arrival order
    logic [SLOTS-1:0]    pick;
    logic [ROW_BITS-1:0] picked_row;
    always_comb begin
        pick = pending & (~pending + 1'b1);
        picked_row = '0;
        for (int slot = 0; slot < SLOTS; slot++) begin
            if (pick[slot]) picked_row = beat_row[slot];
        end
    end

    // a beat is taken once at most one row of the last still waits: that row
    // leaves for the array this cycle
    assign input_ready = (state == STATE_INGEST) && !closing && ((pending & ~pick) == '0);
    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    assign status_fire = status_valid && status_ready;

    always_ff @(posedge clk) begin
        if (rst) begin
            reset_state();
        end else begin
            if (output_fire) begin
                output_valid <= 1'b0;
            end
            case (state)
                STATE_INGEST: begin
                    insert_valid <= (pending != '0);
                    if (pending != '0) begin
                        insert_key <= signed'(picked_row[0 +: FIELD_BITS]);
                        insert_v0  <= signed'(picked_row[FIELD_BITS +: FIELD_BITS]);
                        insert_v1  <= signed'(picked_row[2*FIELD_BITS +: FIELD_BITS]);
                        insert_v2  <= signed'(picked_row[3*FIELD_BITS +: FIELD_BITS]);
                    end
                    pending <= pending & ~pick;
                    if (insert_valid) begin
                        insert_row(insert_key, insert_v0, insert_v1, insert_v2);
                    end
                    if (input_fire) begin
                        for (int slot = 0; slot < SLOTS; slot++) begin
                            beat_row[slot] <= input_data[ROW_BITS*slot +: ROW_BITS];
                        end
                        pending <= candidate;
                        closing <= input_last;
                    end
                    if (closing && pending == '0 && !insert_valid) begin
                        // every candidate of the last beat is in the array
                        state <= STATE_DRAIN_INIT;
                    end
                end
                STATE_DRAIN_INIT: begin
                    rem <= fill;
                    top_count <= 64'(fill);
                    state <= (fill == 0) ? STATE_STATUS : STATE_DRAIN_LOW;
                end
                STATE_DRAIN_LOW: begin
                    if (!output_valid || output_ready) begin
                        output_valid <= 1'b1;
                        output_data <= 64'({cell_v0[0], cell_key[0]});  // w0 = {v0, key}
                        output_last <= 1'b0;
                        state <= STATE_DRAIN_HIGH;
                    end
                end
                STATE_DRAIN_HIGH: begin
                    if (!output_valid || output_ready) begin
                        output_valid <= 1'b1;
                        output_data <= 64'({cell_v2[0], cell_v1[0]});  // w1 = {v2, v1}
                        output_last <= (rem == 1);
                        shift_out();
                        rem <= rem - 1;
                        state <= (rem == 1) ? STATE_STATUS : STATE_DRAIN_LOW;
                    end
                end
                STATE_STATUS: begin
                    if (!status_valid) begin
                        if (!output_valid || output_ready) begin
                            status_valid <= 1'b1;
                            status_error <= 1'b0;
                            status_error_code <= 8'd0;
                        end
                    end else if (status_fire) begin
                        reset_stream_state();
                    end
                end
                default: reset_state();
            endcase
        end
    end

    // dau_streaming_top_k's insert: each cell keeps its value, takes the
    // arriving row, or takes its left neighbour's old value. qual is monotonic
    // (empties and strictly-smaller keys sit at the tail), so exactly one cell
    // takes the new row and everything from there shifts right, dropping the
    // tail when full; a row no cell qualifies for changes nothing.
    task automatic insert_row(input logic signed [FIELD_BITS-1:0] rk, rv0, rv1, rv2);
        logic qual [K];
        begin
            for (int i = 0; i < K; i++)
                qual[i] = (!cell_valid[i]) || (cell_key[i] < rk);
            for (int i = 0; i < K; i++) begin
                if (qual[i] && (i == 0 || !qual[i-1])) begin
                    cell_valid[i] <= 1'b1;
                    cell_key[i]   <= rk;
                    cell_v0[i]    <= rv0;
                    cell_v1[i]    <= rv1;
                    cell_v2[i]    <= rv2;
                end else if (qual[i]) begin  // i > 0 && qual[i-1]: shift right
                    cell_valid[i] <= cell_valid[i-1];
                    cell_key[i]   <= cell_key[i-1];
                    cell_v0[i]    <= cell_v0[i-1];
                    cell_v1[i]    <= cell_v1[i-1];
                    cell_v2[i]    <= cell_v2[i-1];
                end
                // else: keep (no assignment)
            end
            if (fill < K[CW-1:0]) fill <= fill + 1'b1;
        end
    endtask

    task automatic shift_out;
        begin
            for (int i = 0; i < K - 1; i++) begin
                cell_valid[i] <= cell_valid[i+1];
                cell_key[i]   <= cell_key[i+1];
                cell_v0[i]    <= cell_v0[i+1];
                cell_v1[i]    <= cell_v1[i+1];
                cell_v2[i]    <= cell_v2[i+1];
            end
            cell_valid[K-1] <= 1'b0;
        end
    endtask

    task automatic reset_stream_state;
        begin
            state <= STATE_INGEST;
            fill <= '0;
            rem <= '0;
            pending <= '0;
            closing <= 1'b0;
            insert_valid <= 1'b0;
            top_count <= 64'd0;
            output_valid <= 1'b0;
            output_data <= 64'd0;
            output_last <= 1'b0;
            status_valid <= 1'b0;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
            for (int i = 0; i < K; i++) cell_valid[i] <= 1'b0;
        end
    endtask

    task automatic reset_state;
        begin
            reset_stream_state();
            insert_key <= '0;
            insert_v0 <= '0;
            insert_v1 <= '0;
            insert_v2 <= '0;
            for (int slot = 0; slot < SLOTS; slot++) beat_row[slot] <= '0;
            for (int i = 0; i < K; i++) begin
                cell_key[i] <= '0;
                cell_v0[i] <= '0;
                cell_v1[i] <= '0;
                cell_v2[i] <= '0;
            end
        end
    endtask
endmodule

`default_nettype wire
