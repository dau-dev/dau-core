`default_nettype none

`include "types.svh"

// Wide-lane key-set membership filter: SLOTS whole 16-byte quad rows per
// beat, slot s at [128*s +: 128], each row {aux1, aux0, value, key}. It is
// dau_key_membership_filter widened to SLOTS rows per beat: whole rows keep
// or drop by whether the row key (the row's first KEY_WIDTH lane) is a
// member of a build set held in an on-chip bitmap, and the set is loaded in
// a LOAD batch before the PROBE batches that read it.
//
//   * cfg_load=1 (LOAD batch): the input stream is the KEY_SPACE-bit bitmap
//     image, KEY_SPACE/64 little-endian 64-bit words (word w bit b is id
//     64*w+b), 2*SLOTS words a beat with word i of a beat at [64*i +: 64].
//     It is the 64-bit core's image, so a front unpacker in bypass delivers
//     it unchanged. Nothing is forwarded; the batch closes out with a
//     success status. An image of another length reports ERR_LOAD.
//   * cfg_load=0 (PROBE batch): the reserved ALL-ONES row is the PAD and
//     passes unchanged, neither looked up nor counted. A row the mode does
//     not keep is replaced by PAD: positions are preserved and nothing is
//     compacted. Silent on success, as every wide chain stage is; even a
//     batch that keeps no row forwards its final beat as pads.
//
// Membership is EXACT over the id space [0, KEY_SPACE); a key outside it is
// a non-member. cfg_mode selects semi (keep members) or anti (keep
// non-members). cfg_kind names the structure: EXACT_BITMAP (1) is built;
// any other value drains the batch and reports ERR_CONFIG. Config latches
// on the first beat of a batch.
//
// A beat is SLOTS lookups in one cycle. A block RAM has two ports, so the
// bitmap is held in ceil(SLOTS/2) copies, each read by two slots; a LOAD
// writes every copy through its first port, one word a cycle. The probe is
// a six-stage pipeline stalled as a whole: the read address, the address
// at each copy, the RAM, the RAM's output register, the keep bit, the
// output beat.
module dau_wide_key_membership_filter #(
    parameter int SLOTS = 4,          // quad rows per beat: 1, 2, 4, or 8
    // dictionary-id space (bitmap width in bits); a positive multiple of
    // SLOTS*128, so the image is whole beats
    parameter int KEY_SPACE = 4096,
    // The ELEMENT TYPE of the key lane, as encoded by types.svh; see
    // dau_key_membership_filter. The key is a dictionary id, so a float has
    // no meaning here.
    parameter int KEY_WIDTH = `DAU_TYPE_INT32
) (
    input  wire logic                 clk,
    input  wire logic                 rst,
    input  wire logic                 cfg_load,   // 1 = load the bitmap image, 0 = probe rows
    input  wire logic                 cfg_mode,   // 0 = semi (keep members), 1 = anti (keep non-members)
    input  wire logic [1:0]           cfg_kind,   // membership structure: 1 = EXACT_BITMAP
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
    output logic [63:0]               selected_count
);
    localparam int WORDS      = KEY_SPACE / 64;
    localparam int AWIDTH     = (WORDS <= 1) ? 1 : $clog2(WORDS);
    localparam int BEAT_WORDS = 2 * SLOTS;
    localparam int IWIDTH     = $clog2(BEAT_WORDS);
    localparam int COPIES     = (SLOTS + 1) / 2;
    localparam logic [31:0] KEY_SPACE_U = KEY_SPACE;
    localparam logic [AWIDTH-1:0] LAST_WORD = AWIDTH'(WORDS - 1);
    localparam int KEY_BITS     = `DAU_TYPE_WIDTH(KEY_WIDTH);
    localparam int KEY_IS_FLOAT = `DAU_TYPE_IS_FLOAT(KEY_WIDTH);

    localparam logic [1:0] KIND_EXACT_BITMAP = 2'd1;
    localparam logic       MODE_ANTI = 1'b1;
    localparam logic [7:0] ERR_CONFIG = 8'd1;
    localparam logic [7:0] ERR_LOAD   = 8'd3;
    localparam logic [127:0] PAD_ROW = {128{1'b1}};

    if (!(SLOTS == 1 || SLOTS == 2 || SLOTS == 4 || SLOTS == 8)) begin : g_bad_slots
        $error("SLOTS must be 1, 2, 4, or 8");
    end
    if (KEY_SPACE <= 0 || (KEY_SPACE % (SLOTS * 128)) != 0) begin : g_bad_key_space
        $error("KEY_SPACE must be a positive multiple of SLOTS*128");
    end
    if (KEY_BITS < 8 || KEY_BITS > 32 || (64 % KEY_BITS) != 0) begin : g_key_width_check
        $error("KEY_WIDTH must divide 64 and lie in [8, 32]");
    end
    // A TYPE IS NOT A CAPABILITY: a float bit pattern is not an index into a
    // bitmap. Refuse it at elaboration.
    if (KEY_IS_FLOAT != 0) begin : g_key_float_check
        $error("KEY_WIDTH must not name a floating-point type: the key is a dictionary id, an integer index");
    end

    typedef enum logic [2:0] {
        S_PROBE,       // idle, or filtering one beat of SLOTS rows per cycle
        S_LOAD_WRITE,  // writing the held image beat, one word a cycle
        S_LOAD_ACCEPT, // waiting for the next image beat
        S_DISCARD,     // bad kind: consume the batch to input_last, then ERR_CONFIG
        S_DRAIN_LOAD,  // over-long image: consume to input_last, then ERR_LOAD
        S_STATUS       // hold a close-out until accepted
    } state_t;

    state_t state;

    logic batch_open;
    logic batch_input_closed;
    logic active_mode;

    logic advance;
    logic input_fire;
    logic output_fire;
    logic first_beat;
    logic kind_ok;
    logic accepted_probe_beat;

    logic [SLOTS*128-1:0]  load_beat;
    logic                  load_beat_last;
    logic [IWIDTH-1:0]     load_index;
    logic [AWIDTH-1:0]     load_addr;
    logic                  load_overflow;  // the image already filled the bitmap
    logic                  load_we;
    logic [63:0]           load_word;

    // stage 0: the beat and each slot's read address
    logic                  valid0;
    logic                  last0;
    logic [SLOTS*128-1:0]  data0;
    logic [AWIDTH-1:0]     addr0 [0:SLOTS-1];
    logic [5:0]            bit0 [0:SLOTS-1];
    logic [SLOTS-1:0]      in_range0;
    // the address at each copy (registered inside g_copy) and the beat
    // beside it: a large bitmap spans tens of block RAMs, and one register
    // cannot reach all of them in a cycle
    logic                  valid_at_copy;
    logic                  last_at_copy;
    logic [SLOTS*128-1:0]  data_at_copy;
    logic [5:0]            bit_at_copy [0:SLOTS-1];
    logic [SLOTS-1:0]      in_range_at_copy;
    // stage 1: the RAM read
    logic                  valid1;
    logic                  last1;
    logic [SLOTS*128-1:0]  data1;
    logic [5:0]            bit1 [0:SLOTS-1];
    logic [SLOTS-1:0]      in_range1;
    logic [63:0]           word1 [0:SLOTS-1];
    // stage 2: the RAM's output register
    logic                  valid2;
    logic                  last2;
    logic [SLOTS*128-1:0]  data2;
    logic [5:0]            bit2 [0:SLOTS-1];
    logic [SLOTS-1:0]      in_range2;
    logic [63:0]           word2 [0:SLOTS-1];
    // stage 3: the keep bit
    logic                  valid3;
    logic                  last3;
    logic [SLOTS*128-1:0]  data3;
    logic [SLOTS-1:0]      keep3;
    logic [SLOTS-1:0]      pad3;

    logic [31:0]           key_in [0:SLOTS-1];
    logic [SLOTS-1:0]      key_in_range;
    logic [SLOTS-1:0]      keep_next;
    logic [SLOTS-1:0]      pad_next;
    logic [SLOTS*128-1:0]  filtered3;
    logic [3:0]            kept3;

    assign advance = !output_valid || output_ready;
    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    assign first_beat = !batch_open;
    assign kind_ok = (cfg_kind == KIND_EXACT_BITMAP);

    always_comb begin
        unique case (state)
            S_PROBE:       input_ready = advance && !batch_input_closed;
            S_LOAD_ACCEPT, S_DISCARD, S_DRAIN_LOAD: input_ready = 1'b1;
            default:       input_ready = 1'b0;  // S_LOAD_WRITE, S_STATUS
        endcase
    end

    assign accepted_probe_beat = input_fire && (state == S_PROBE) && (!first_beat || (kind_ok && !cfg_load));

    assign load_we = (state == S_LOAD_WRITE) && !load_overflow;
    assign load_word = load_beat[64*load_index +: 64];

    // the bitmap: COPIES true-dual-port memories of WORDS x 64 bits. Port A
    // writes during a LOAD and reads slot 2c otherwise; port B reads slot
    // 2c+1. Zero-initialised, so a probe before any load reads an empty set.
    for (genvar c = 0; c < COPIES; c++) begin : g_copy
        (* ram_style = "block" *) logic [63:0] mem [0:WORDS-1];
        // capped fan-out lets synthesis replicate each address register
        // beside the block RAMs it drives
        (* max_fanout = 16 *) logic [AWIDTH-1:0] probe_addr_a;
        logic [AWIDTH-1:0] addr_a;
        logic [63:0]       read_a;

        initial begin
            for (int i = 0; i < WORDS; i++) mem[i] = 64'd0;
        end

        assign addr_a = (state == S_LOAD_WRITE) ? load_addr : probe_addr_a;

        always_ff @(posedge clk) begin
            if (advance) begin
                probe_addr_a <= addr0[2*c];
            end
        end

        always_ff @(posedge clk) begin
            if (load_we) begin
                mem[addr_a] <= load_word;
            end else if (advance) begin
                read_a <= mem[addr_a];
            end
        end
        assign word1[2*c] = read_a;

        if (2*c + 1 < SLOTS) begin : g_port_b
            (* max_fanout = 16 *) logic [AWIDTH-1:0] probe_addr_b;
            logic [63:0] read_b;
            always_ff @(posedge clk) begin
                if (advance) begin
                    probe_addr_b <= addr0[2*c+1];
                    read_b <= mem[probe_addr_b];
                end
            end
            assign word1[2*c+1] = read_b;
        end
    end

    // a key outside [0, KEY_SPACE) fails one unsigned compare (a negative
    // reads as >= 2**(KEY_BITS-1)) and is a non-member; its address is
    // clamped inside the memory
    always_comb begin
        for (int s = 0; s < SLOTS; s++) begin
            key_in[s] = 32'(input_data[128*s +: KEY_BITS]);
            key_in_range[s] = (key_in[s] < KEY_SPACE_U);
        end
    end

    always_comb begin
        for (int s = 0; s < SLOTS; s++) begin
            pad_next[s] = (data2[128*s +: 128] == PAD_ROW);
            keep_next[s] = (in_range2[s] && word2[s][bit2[s]]) ^ (active_mode == MODE_ANTI);
        end
    end

    always_comb begin
        filtered3 = data3;
        kept3 = 4'd0;
        for (int s = 0; s < SLOTS; s++) begin
            if (!pad3[s]) begin
                if (keep3[s]) begin
                    kept3 = kept3 + 4'd1;
                end else begin
                    filtered3[128*s +: 128] = PAD_ROW;
                end
            end
        end
    end

    // the probe pipeline's data registers: no reset, stalled as a whole
    always_ff @(posedge clk) begin
        if (advance) begin
            for (int s = 0; s < SLOTS; s++) begin
                in_range0[s] <= key_in_range[s];
                addr0[s] <= key_in_range[s] ? key_in[s][6 +: AWIDTH] : '0;
                bit0[s] <= key_in[s][5:0];
            end
            data0 <= input_data;
            last0 <= input_last;

            data_at_copy <= data0;
            last_at_copy <= last0;
            bit_at_copy <= bit0;
            in_range_at_copy <= in_range0;

            data1 <= data_at_copy;
            last1 <= last_at_copy;
            bit1 <= bit_at_copy;
            in_range1 <= in_range_at_copy;

            data2 <= data1;
            last2 <= last1;
            bit2 <= bit1;
            in_range2 <= in_range1;
            word2 <= word1;

            data3 <= data2;
            last3 <= last2;
            keep3 <= keep_next;
            pad3 <= pad_next;

            output_data <= filtered3;
            output_last <= last3;
        end
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            reset_state();
        end else begin
            if (advance) begin
                valid0 <= accepted_probe_beat;
                valid_at_copy <= valid0;
                valid1 <= valid_at_copy;
                valid2 <= valid1;
                valid3 <= valid2;
                output_valid <= valid3;
                if (valid3) begin
                    selected_count <= selected_count + {60'd0, kept3};
                end
            end

            if (output_fire && output_last) begin
                batch_open <= 1'b0;
                batch_input_closed <= 1'b0;
            end

            case (state)
                S_PROBE: begin
                    if (input_fire && first_beat) begin
                        selected_count <= 64'd0;
                        if (!kind_ok) begin
                            // config precedence over stream shape: drain the
                            // batch, then CONFIG
                            if (input_last) raise_error(ERR_CONFIG);
                            else state <= S_DISCARD;
                        end else if (cfg_load) begin
                            load_beat <= input_data;
                            load_beat_last <= input_last;
                            load_index <= '0;
                            load_addr <= '0;
                            load_overflow <= 1'b0;
                            state <= S_LOAD_WRITE;
                        end else begin
                            batch_open <= 1'b1;
                            active_mode <= cfg_mode;
                            if (input_last) batch_input_closed <= 1'b1;
                        end
                    end else if (input_fire && input_last) begin
                        batch_input_closed <= 1'b1;
                    end
                end
                S_LOAD_WRITE: begin
                    load_index <= load_index + IWIDTH'(1);
                    if (load_addr == LAST_WORD) load_overflow <= 1'b1;
                    else load_addr <= load_addr + AWIDTH'(1);
                    if (load_index == IWIDTH'(BEAT_WORDS - 1)) begin
                        if (load_beat_last) begin
                            // the image is exact when its last word is the
                            // bitmap's last word
                            if (!load_overflow && (load_addr == LAST_WORD)) raise_success();
                            else raise_error(ERR_LOAD);
                        end else if (load_overflow || (load_addr == LAST_WORD)) begin
                            state <= S_DRAIN_LOAD;
                        end else begin
                            state <= S_LOAD_ACCEPT;
                        end
                    end
                end
                S_LOAD_ACCEPT: begin
                    if (input_fire) begin
                        load_beat <= input_data;
                        load_beat_last <= input_last;
                        load_index <= '0;
                        state <= S_LOAD_WRITE;
                    end
                end
                S_DISCARD: begin
                    if (input_fire && input_last) raise_error(ERR_CONFIG);
                end
                S_DRAIN_LOAD: begin
                    if (input_fire && input_last) raise_error(ERR_LOAD);
                end
                S_STATUS: begin
                    if (status_valid && status_ready) begin
                        status_valid <= 1'b0;
                        status_error <= 1'b0;
                        status_error_code <= 8'd0;
                        state <= S_PROBE;
                    end
                end
                default: reset_state();
            endcase
        end
    end

    task automatic raise_success;
        begin
            status_valid <= 1'b1;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
            state <= S_STATUS;
        end
    endtask

    task automatic raise_error(input logic [7:0] code);
        begin
            selected_count <= 64'd0;
            status_valid <= 1'b1;
            status_error <= 1'b1;
            status_error_code <= code;
            state <= S_STATUS;
        end
    endtask

    task automatic reset_state;
        begin
            state <= S_PROBE;
            batch_open <= 1'b0;
            batch_input_closed <= 1'b0;
            active_mode <= 1'b0;
            load_beat_last <= 1'b0;
            load_index <= '0;
            load_addr <= '0;
            load_overflow <= 1'b0;
            valid0 <= 1'b0;
            valid_at_copy <= 1'b0;
            valid1 <= 1'b0;
            valid2 <= 1'b0;
            valid3 <= 1'b0;
            output_valid <= 1'b0;
            status_valid <= 1'b0;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
            selected_count <= 64'd0;
        end
    endtask
endmodule

`default_nettype wire
