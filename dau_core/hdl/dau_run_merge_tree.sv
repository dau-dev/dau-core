`default_nettype none

`include "types.svh"

// Run merge tree: FAN_IN sorted runs of 16-byte quad rows in, one sorted run
// out at one row per cycle. Input i carries one run, ascending by its signed
// key (field 0), with input_last on the run's last row; the output is every
// row of the FAN_IN runs ascending by key, with output_last on the last one.
// Equal keys leave in input order (input 0 first) and, within an input, in
// arrival order, so merging runs cut in order from one table is stable.
// Matches dau_core.operators.merge_sorted_row_runs.
//
// An input with no run in this merge sends one all-ones PAD row with
// input_last. When every input does, the output is one PAD row with
// output_last.
//
// It is a binary tree of two-way mergers, FAN_IN - 1 of them. A merger takes
// the smaller of its two inputs' heads, the lower input's on a tie, and
// registers it; each of its inputs is a two-entry buffer, so a merger whose
// output moves every cycle is fed every cycle and the root emits a row per
// cycle once its buffers have filled. After a merge's last row the tree
// takes the next run from every input.
module dau_run_merge_tree #(
    parameter int FAN_IN = 8,  // runs merged at a time: a power of two >= 2
    // The ELEMENT TYPE of the sort key, as encoded by types.svh: the lowest
    // lane of the row, the only one compared. The merge orders
    // two's-complement magnitudes, so the type must be signed and non-float.
    parameter int KEY_WIDTH = `DAU_TYPE_INT32
) (
    input  wire logic                  clk,
    input  wire logic                  rst,
    input  wire logic [FAN_IN-1:0]     input_valid,
    output logic [FAN_IN-1:0]          input_ready,
    input  wire logic [FAN_IN*128-1:0] input_data,
    input  wire logic [FAN_IN-1:0]     input_last,
    output logic                       output_valid,
    input  wire logic                  output_ready,
    output logic [127:0]               output_data,
    output logic                       output_last
);
    localparam int ROW_BITS = 128;
    localparam int LEVELS = $clog2(FAN_IN);
    // an entry: {no row, last of its run, the row}
    localparam int ENTRY_BITS = ROW_BITS + 2;
    localparam int RUN_LAST = ROW_BITS;
    localparam int EMPTY = ROW_BITS + 1;
    localparam logic [ROW_BITS-1:0] PAD_ROW = {ROW_BITS{1'b1}};
    localparam logic [ENTRY_BITS-1:0] EMPTY_RUN = {2'b11, {ROW_BITS{1'b0}}};
    localparam int KEY_BITS      = `DAU_TYPE_WIDTH(KEY_WIDTH);
    localparam int KEY_IS_FLOAT  = `DAU_TYPE_IS_FLOAT(KEY_WIDTH);
    localparam int KEY_IS_SIGNED = `DAU_TYPE_IS_SIGNED(KEY_WIDTH);

    if (FAN_IN < 2 || (FAN_IN & (FAN_IN - 1)) != 0) begin : g_fan_in_check
        $error("FAN_IN must be a power of two >= 2");
    end
    if (KEY_BITS < 8 || KEY_BITS > 32 || (ROW_BITS % KEY_BITS) != 0) begin : g_key_width_check
        $error("KEY_WIDTH must divide 128 and lie in [8, 32]");
    end
    // A TYPE IS NOT A CAPABILITY: see dau_bitonic_sorter.
    if (KEY_IS_FLOAT != 0) begin : g_key_float_check
        $error("KEY_WIDTH must not name a floating-point type: this core orders two's-complement integers");
    end
    if (KEY_IS_SIGNED == 0) begin : g_key_signed_check
        $error("KEY_WIDTH must not name an unsigned type: this core orders two's-complement integers");
    end

    // the streams between levels: level 0 is the inputs, level LEVELS the
    // output; level l has FAN_IN >> l streams, kept in the low indices
    logic                  stream_valid [LEVELS+1][FAN_IN];
    logic                  stream_ready [LEVELS+1][FAN_IN];
    logic [ENTRY_BITS-1:0] stream_entry [LEVELS+1][FAN_IN];

    for (genvar leaf = 0; leaf < FAN_IN; leaf++) begin : g_leaf
        wire [ROW_BITS-1:0] row = input_data[ROW_BITS*leaf +: ROW_BITS];
        assign stream_valid[0][leaf] = input_valid[leaf];
        assign input_ready[leaf] = stream_ready[0][leaf];
        // a PAD is the run that has no rows; it is its own last entry
        assign stream_entry[0][leaf] = (row == PAD_ROW) ? EMPTY_RUN : {1'b0, input_last[leaf], row};
    end

    for (genvar level = 0; level < LEVELS; level++) begin : g_level
        for (genvar node = 0; node < (FAN_IN >> (level + 1)); node++) begin : g_node
            // a two-way merger over streams 2*node (first) and 2*node+1
            logic                  buffer_valid [2];
            logic [ENTRY_BITS-1:0] buffer_head [2];
            logic                  buffer_pop [2];

            for (genvar side = 0; side < 2; side++) begin : g_buffer
                // two entries: the head and the one behind it
                logic                  head_valid;
                logic [ENTRY_BITS-1:0] head_data;
                logic                  next_valid;
                logic [ENTRY_BITS-1:0] next_data;
                assign buffer_valid[side] = head_valid;
                assign buffer_head[side] = head_data;
                assign stream_ready[level][2*node+side] = !next_valid;
                wire push = stream_valid[level][2*node+side] && !next_valid;
                wire pop_fire = buffer_pop[side] && head_valid;

                always_ff @(posedge clk) begin
                    if (rst) begin
                        head_valid <= 1'b0;
                        next_valid <= 1'b0;
                        head_data <= '0;
                        next_data <= '0;
                    end else if (!head_valid || pop_fire) begin
                        // the head is free: the entry behind it moves up, or
                        // the arriving one goes straight to it
                        if (next_valid) begin
                            head_data <= next_data;
                            next_valid <= 1'b0;
                        end else begin
                            head_valid <= push;
                            head_data <= stream_entry[level][2*node+side];
                        end
                    end else if (push) begin
                        next_valid <= 1'b1;
                        next_data <= stream_entry[level][2*node+side];
                    end
                end
            end

            // the merge in progress: which of its two runs are finished
            logic                  first_done;
            logic                  second_done;
            logic                  out_valid;
            logic [ENTRY_BITS-1:0] out_entry;
            assign stream_valid[level+1][node] = out_valid;
            assign stream_entry[level+1][node] = out_entry;

            wire can_emit = !out_valid || stream_ready[level+1][node];
            wire signed [KEY_BITS-1:0] first_key = signed'(buffer_head[0][KEY_BITS-1:0]);
            wire signed [KEY_BITS-1:0] second_key = signed'(buffer_head[1][KEY_BITS-1:0]);

            always_comb begin
                buffer_pop[0] = 1'b0;
                buffer_pop[1] = 1'b0;
                if (can_emit) begin
                    if (!first_done && buffer_valid[0] && buffer_head[0][EMPTY]) begin
                        // an empty run is taken before any row of its merge
                        buffer_pop[0] = 1'b1;
                    end else if (!second_done && buffer_valid[1] && buffer_head[1][EMPTY]) begin
                        buffer_pop[1] = 1'b1;
                    end else if (!first_done && !second_done) begin
                        if (buffer_valid[0] && buffer_valid[1]) begin
                            // the lower input's row on a tie
                            if (second_key < first_key) buffer_pop[1] = 1'b1;
                            else buffer_pop[0] = 1'b1;
                        end
                    end else if (!first_done) begin
                        buffer_pop[0] = buffer_valid[0];
                    end else begin
                        buffer_pop[1] = buffer_valid[1];
                    end
                end
            end

            wire taking = buffer_pop[0] || buffer_pop[1];
            wire [ENTRY_BITS-1:0] taken = buffer_pop[0] ? buffer_head[0] : buffer_head[1];
            wire first_done_next = first_done || (buffer_pop[0] && buffer_head[0][RUN_LAST]);
            wire second_done_next = second_done || (buffer_pop[1] && buffer_head[1][RUN_LAST]);
            wire merge_done = taking && first_done_next && second_done_next;

            always_ff @(posedge clk) begin
                if (rst) begin
                    first_done <= 1'b0;
                    second_done <= 1'b0;
                    out_valid <= 1'b0;
                    out_entry <= '0;
                end else begin
                    if (out_valid && stream_ready[level+1][node]) begin
                        out_valid <= 1'b0;
                    end
                    if (taking) begin
                        if (!taken[EMPTY]) begin
                            out_valid <= 1'b1;
                            out_entry <= {1'b0, merge_done, taken[ROW_BITS-1:0]};
                        end else if (merge_done) begin
                            // two empty runs merge to an empty run
                            out_valid <= 1'b1;
                            out_entry <= EMPTY_RUN;
                        end
                        first_done <= merge_done ? 1'b0 : first_done_next;
                        second_done <= merge_done ? 1'b0 : second_done_next;
                    end
                end
            end
        end
    end

    assign output_valid = stream_valid[LEVELS][0];
    assign stream_ready[LEVELS][0] = output_ready;
    assign output_data = stream_entry[LEVELS][0][EMPTY] ? PAD_ROW : stream_entry[LEVELS][0][ROW_BITS-1:0];
    assign output_last = stream_entry[LEVELS][0][RUN_LAST];
endmodule

`default_nettype wire
