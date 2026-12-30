`default_nettype none

// Record terminal: the closing core of a lane whose other stages are all
// silent on success. A lane ends in a core that reports a count and raises
// the batch's one success close-out (the record writer's done waits on a
// consumed producer status); a row stage does neither, so a lane of row
// stages alone has nothing to end in. This core is that end. It forwards
// RECORD_WORDS-word records unchanged, counts them, and closes the batch
// out. dau_core.operators.terminate_records is the golden.
//
// Contract:
//   - input:  standard valid/ready/data/last over 64-bit words, RECORD_WORDS
//             words per record, records back to back. The batch is framed by
//             input_last alone, as the row stages before it frame theirs:
//             there is no configuration and no row count to latch.
//   - output: every word, in order and unchanged, with output_last on the
//             batch's last word.
//   - status: one close-out per batch, raised after the batch's last word
//             has left, so a status never overtakes a word. record_count is
//             the number of whole records forwarded; it is valid with the
//             status and holds until the next batch's first word.
//
// A batch whose input_last arrives on a word that is not a record's last is
// a torn record. The core cannot tell before that word, and the words
// before it have already left, so the torn word is forwarded like any
// other (output_last still rides it) and the close-out that follows is
// ERR_STREAM with record_count zero.
//
// A batch of zero records cannot be put on this stream: input_last rides a
// word, so a batch has at least one. A stage upstream that forwards nothing
// closes that batch out itself (the row filter and the dispatcher do), and
// this core never sees it; record_count then still reads the last batch
// that did arrive.
//
// Rate: one word per cycle into a ready sink, so one record per
// RECORD_WORDS cycles. The output is registered and input_ready is a
// function of registers only: a second slot behind the output register
// takes the word accepted in the cycle the sink stalls, so no path runs
// from output_ready to input_ready. A batch's close costs the cycles its
// last word takes to leave plus the status handshake.
module dau_record_terminal #(
    parameter int RECORD_WORDS = 1  // 64-bit words per record
) (
    input  wire logic        clk,
    input  wire logic        rst,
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
    localparam int IDX_W = (RECORD_WORDS <= 1) ? 1 : $clog2(RECORD_WORDS);
    localparam logic [IDX_W-1:0] LAST_WORD = IDX_W'(RECORD_WORDS - 1);

    // no ERR_CONFIG: the core has no configuration. The torn-record code
    // keeps the palette's value.
    localparam logic [7:0] ERR_STREAM = 8'd2;

    if (RECORD_WORDS < 1 || RECORD_WORDS > 16) begin : g_record_words_check
        $error("RECORD_WORDS must be in [1, 16]");
    end

    typedef enum logic [1:0] {
        S_FORWARD,  // accept the batch's words
        S_DRAIN,    // the batch's last word is in: wait for it to leave
        S_STATUS    // hold the close-out until accepted
    } state_t;

    state_t state;

    // the slot behind the output register
    logic        held_valid;
    logic [63:0] held_data;
    logic        held_last;

    logic [IDX_W-1:0] word_index;  // where the next word falls in its record
    logic             batch_open;
    logic             torn;

    logic input_fire;
    logic output_fire;
    logic record_end;

    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    assign input_ready = (state == S_FORWARD) && !held_valid;
    assign record_end = (word_index == LAST_WORD);

    always_ff @(posedge clk) begin
        if (rst) begin
            reset_state();
        end else begin
            // an accepted output beat is replaced by the held word, if any
            if (output_fire) begin
                output_valid <= held_valid;
                output_data <= held_data;
                output_last <= held_valid && held_last;
                held_valid <= 1'b0;
            end

            case (state)
                S_FORWARD: begin
                    if (input_fire) begin
                        // input_ready says the held slot is empty, so the
                        // word lands there only when the output register is
                        // occupied and not leaving this cycle
                        if (output_valid && !output_ready) begin
                            held_valid <= 1'b1;
                            held_data <= input_data;
                            held_last <= input_last;
                        end else begin
                            output_valid <= 1'b1;
                            output_data <= input_data;
                            output_last <= input_last;
                        end
                        // a batch's first word restarts the count
                        batch_open <= 1'b1;
                        record_count <= (batch_open ? record_count : 64'd0) + (record_end ? 64'd1 : 64'd0);
                        word_index <= record_end ? '0 : word_index + IDX_W'(1);
                        if (input_last) begin
                            torn <= !record_end;
                            state <= S_DRAIN;
                        end
                    end
                end
                S_DRAIN: begin
                    if (!held_valid && (!output_valid || output_ready)) begin
                        status_valid <= 1'b1;
                        status_error <= torn;
                        status_error_code <= torn ? ERR_STREAM : 8'd0;
                        if (torn) begin
                            record_count <= 64'd0;
                        end
                        batch_open <= 1'b0;
                        word_index <= '0;
                        state <= S_STATUS;
                    end
                end
                S_STATUS: begin
                    if (status_valid && status_ready) begin
                        status_valid <= 1'b0;
                        status_error <= 1'b0;
                        status_error_code <= 8'd0;
                        state <= S_FORWARD;
                    end
                end
                default: reset_state();
            endcase
        end
    end

    task automatic reset_state;
        begin
            state <= S_FORWARD;
            held_valid <= 1'b0;
            held_data <= 64'd0;
            held_last <= 1'b0;
            word_index <= '0;
            batch_open <= 1'b0;
            torn <= 1'b0;
            output_valid <= 1'b0;
            output_data <= 64'd0;
            output_last <= 1'b0;
            status_valid <= 1'b0;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
            record_count <= 64'd0;
        end
    endtask
endmodule

`default_nettype wire
