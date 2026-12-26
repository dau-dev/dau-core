`default_nettype none

`include "types.svh"

// Row-unpack front-end feed core: widens a stream of PACKED rows into the
// standard 16-byte quad rows the operator cores consume. Each input
// word carries one complete packed row (<=64 bits of the 64-bit word); the
// core bit-extracts four configured fields, sign- or zero-extends each to
// FIELD_WIDTH, and emits the 16-byte quad row as two 64-bit words
// (w0 = {value, key}, w1 = {aux1, aux0}; field i is the i-th FIELD_BITS lane in
// (key, value, aux0, aux1) order — field 0 = key = w0.lo — byte-identical to
// what the pair-key partition / row filters / row map / field-sum cores
// expect). One input word in, two output words out, order and count
// preserved. dau_core.operators.unpack_rows is the golden.
//
// Why this core exists: an Artix-7 scan feed is DDR-BYTE-bandwidth-bound
// (~970 MB/s profiled). Staging rows PACKED to DDR (fewer bytes/row) and
// widening them on-chip here ~doubles rows/sec off DDR AND halves the host
// DMA, with the operators downstream unchanged. It covers packed rows up to
// 64 bits (the SF1 q6 layout is 56 bits, q1 is 41).
//
// Each output field i is bits packed[cfg_field{i}_offset +: cfg_field{i}_width]
// (offset 0..63, width 1..FIELD_BITS) sign-extended when cfg_field{i}_signed
// else zero-extended. A field descriptor with width==0, width>FIELD_BITS, or
// offset+width>64 is invalid: config precedence (checked at the first row)
// drains the batch, then reports ERR_CONFIG.
//
// LAYOUTS: the core holds LAYOUTS sets of field descriptors and cfg_layout
// picks the one a batch is read in, sampled at the first row. Each descriptor
// port is LAYOUTS entries wide, layout l's at [6*l +: 6] (its signed bit at
// [l]). The descriptors are NOT sampled: they must hold while a batch is
// open, and a design binds them to constants, so each layout's extraction is
// wiring and the layouts cost one multiplexer on the row. That is the point
// of the parameter. One layout wide enough for every table a design reads
// can need more than the 64 bits of a packed word, and descriptors a host
// writes turn the wiring into shifters between the reader and every lane
// (1.7 ns short of 150 MHz on a K325T). A cfg_layout of LAYOUTS or more is
// ERR_CONFIG.
//
// BYPASS mode (cfg_bypass, batch-latched at the first row like the layout
// choice): when set, the input is already the 16-byte quad row —
// TWO 64-bit words per row, batch-last on the row's second word — and the core
// forwards each word to the output byte-identically, at 64 bits out with ZERO
// added latency (a true input->output wire, not widen-then-renarrow) and at a
// wider output through the output register, so the bypass baseline
// measures the operators-only path with the host packing removed. The field
// descriptors are unused in bypass (not required, not checked). This lets ONE
// bitstream benchmark packed (cfg_bypass=0) vs unpacked (cfg_bypass=1) rows on
// the same silicon, isolating the host packing overhead. The passthrough is
// gated so a prior unpack batch's still-draining output tail is never
// overtaken across a mode change (the emit-drain re-arm gate holds in both
// modes). Because a bypass row is two words, input_last is only legal on a
// row's w1 (odd word); input_last on a w0 is a torn row that invalidates the
// batch and reports ERR_STREAM — the quad-row-core convention (pair-key
// filter, row filter/map, field-sum), never emitting a w0 tagged last.
//
// A composed-pipeline front-end stage: silent on success (the downstream
// core's close-out is authoritative — success_close_out=False), raising its
// own status only for an invalid config (ERR_CONFIG, unpack) or a torn bypass
// row (ERR_STREAM). Unpack framing cannot tear (one input word is always one
// complete packed row); only bypass's two-word framing can. The 2-beat unpack
// output runs through a decoupled emit engine with a drain gate (S_ERR_DRAIN)
// so a following batch's ERR_CONFIG can never overtake this batch's un-drained
// final output beat.
//
// OUT_WIDTH (the rows/cycle axis): 64 (default) emits each quad row as two
// 64-bit beats — the classic quad-stream framing, byte-identical to the
// pre-parameter core. 128 emits ONE whole quad row per beat ({w1, w0}: bits
// [63:0] = {value, key}, [127:64] = {aux1, aux0}), so unpack sustains one
// packed word in / one quad row out PER CYCLE — the shared-front emit cap
// (2 cycles/quad at 64) that silicon showed gates the packed feed is lifted
// without touching the lane operators. In 128-bit bypass the two-word quad
// input is gearboxed into one output beat (w0 latched, the row loaded into the
// output register on its w1 cycle); torn-row and batch-latch semantics
// are unchanged. Any other OUT_WIDTH fails elaboration.
//
// 256, 512 and 1024 carry SLOTS = OUT_WIDTH/128 whole quad rows per beat,
// slot s at [128*s +: 128], and widen the INPUT to match: IN_WIDTH = SLOTS*64,
// packed row s at [64*s +: 64]. This is what lets a packed feed drive a
// SLOTS-wide lane — at OUT_WIDTH=128 the core emits one row per beat and
// starves a wider wide-row chain, which is why q6-packed-wide and q6-wide-sf1
// could not be composed. The field extraction is replicated per slot and is
// purely combinational, so the cost is linear in SLOTS with no new sequencing.
//
// RAGGED TAILS (SLOTS > 1 only): a batch whose row count is not a multiple of
// SLOTS is padded by the host with the reserved ALL-ONES packed word, which
// this core passes through as the reserved ALL-ONES 128-bit PAD row rather
// than unpacking it — the same PAD the wide-row cores already drop in fabric,
// so positions are preserved and no consumer changes. At SLOTS == 1 every
// beat is exactly one row, raggedness cannot arise, and an all-ones packed
// word unpacks normally exactly as the silicon-proven 64/128 builds do.
//
// Because that sentinel only exists at SLOTS > 1, a field layout that can
// PRODUCE all-ones from real data would make a legitimate row indistinguishable
// from a pad — and since the same row unpacks normally at SLOTS == 1, the
// ANSWER WOULD DEPEND ON OUT_WIDTH. So at SLOTS > 1 a layout whose widths sum
// to all 64 bits is refused as ERR_CONFIG, which makes the sentinel unreachable
// by construction rather than by convention. Every real packing has headroom
// (the SF1 q6 layout is 56 bits, q1 is 41).
//
// BYPASS at any width needs TWO input beats per output beat, because a quad
// row is 128 bits against a 64-bit packed row: 2*IN_WIDTH == OUT_WIDTH holds
// for every SLOTS, so the existing gearbox (beat 0 latched, the beat emitted
// on beat 1) generalizes unchanged. What does NOT generalize is the torn-row
// rule: at SLOTS == 1 an input beat is HALF a quad row, so input_last on phase
// 0 is a genuine tear, but at SLOTS > 1 the beat holds SLOTS/2 WHOLE rows and
// a batch with an odd row count ends exactly there. That is a legitimate SHORT
// FINAL BEAT, emitted with its unfilled upper half as PAD — not an error.
//
// In a composition this core is the `front_unpack` of a ScanCompositionSpec:
// placed after the burst reader and before the broadcast/partition fan-out,
// fed by rows the host staged packed with a pack schema derived from the
// column ranges (dau_polars.pack.pack_schema).
module dau_row_unpack #(
    parameter int unsigned OUT_WIDTH = 64,
    // how many sets of field descriptors the core holds; cfg_layout picks one
    // per batch
    parameter int unsigned LAYOUTS = 1,
    // The ELEMENT TYPE of the four widened fields, as encoded by types.svh.
    // This core is FAMILY-COUPLED: its output IS the quad row the operator
    // cores read, so it declares the same element they do or the front feeds
    // them the wrong shape. Four lanes core the 128-bit quad row, which stays
    // the transport unit; a narrower type therefore leaves the rest of the
    // row zero rather than shrinking the beat. A plain signed integer encodes
    // as its own width, so `DAU_TYPE_INT32 is 32 and this emits exactly the
    // four-lane row the core has always emitted.
    //
    // THE PACKED WORD IS NOT THIS ELEMENT. Its 64 bits, the 6-bit offsets and
    // the reserved all-ones pad are the on-DDR framing, not a value's type,
    // and they stay as they are. The per-field cfg_signed is what decides
    // sign against zero extension, so the type's own signedness says nothing
    // here -- only a float, which no bit-extraction can produce, is refused.
    parameter int FIELD_WIDTH = `DAU_TYPE_INT32
) (
    input  wire logic        clk,
    input  wire logic        rst,
    input  wire logic [LAYOUTS*6-1:0] cfg_field0_offset,
    input  wire logic [LAYOUTS*6-1:0] cfg_field0_width,
    input  wire logic [LAYOUTS-1:0]   cfg_field0_signed,
    input  wire logic [LAYOUTS*6-1:0] cfg_field1_offset,
    input  wire logic [LAYOUTS*6-1:0] cfg_field1_width,
    input  wire logic [LAYOUTS-1:0]   cfg_field1_signed,
    input  wire logic [LAYOUTS*6-1:0] cfg_field2_offset,
    input  wire logic [LAYOUTS*6-1:0] cfg_field2_width,
    input  wire logic [LAYOUTS-1:0]   cfg_field2_signed,
    input  wire logic [LAYOUTS*6-1:0] cfg_field3_offset,
    input  wire logic [LAYOUTS*6-1:0] cfg_field3_width,
    input  wire logic [LAYOUTS-1:0]   cfg_field3_signed,
    input  wire logic [1:0]  cfg_layout,
    input  wire logic        cfg_bypass,
    input  wire logic        input_valid,
    output logic             input_ready,
    input  wire logic [((OUT_WIDTH >= 128) ? (OUT_WIDTH / 128) : 1) * 64 - 1:0] input_data,
    input  wire logic        input_last,
    output logic             output_valid,
    input  wire logic        output_ready,
    output logic [OUT_WIDTH-1:0] output_data,
    output logic             output_last,
    output logic             status_valid,
    input  wire logic        status_ready,
    output logic             status_error,
    output logic [7:0]       status_error_code
);
    localparam logic [7:0] ERR_CONFIG = 8'd1;
    localparam logic [7:0] ERR_STREAM = 8'd2;
    // the type, taken apart: the widened fields size off FIELD_BITS and the
    // float fact is what the guard checks the type against
    localparam int FIELD_BITS     = `DAU_TYPE_WIDTH(FIELD_WIDTH);
    localparam int FIELD_IS_FLOAT = `DAU_TYPE_IS_FLOAT(FIELD_WIDTH);

    // rows/cycle axis: WIDE emits SLOTS whole quad rows per beat (EMIT_W0 is
    // the beat's only — and final — beat; EMIT_W1 is unreachable)
    localparam bit WIDE = (OUT_WIDTH >= 128);
    // quad rows per output beat, and the packed rows per input beat that feed
    // them one-for-one
    localparam int unsigned SLOTS = WIDE ? (OUT_WIDTH / 128) : 1;
    localparam int unsigned IN_WIDTH = SLOTS * 64;
    // the reserved ragged-tail pads: an all-ones packed row passes through as
    // the all-ones quad row the wide-row cores already drop (SLOTS > 1 only)
    localparam logic [63:0]  PAD_PACKED = {64{1'b1}};
    localparam logic [127:0] PAD_ROW    = {128{1'b1}};
    if (OUT_WIDTH != 64 && OUT_WIDTH != 128 && OUT_WIDTH != 256 && OUT_WIDTH != 512 && OUT_WIDTH != 1024) begin : g_bad_out_width
        $fatal(1, "dau_row_unpack: OUT_WIDTH must be 64, 128, 256, 512, or 1024");
    end
    // cfg_layout is two bits
    if (LAYOUTS < 1 || LAYOUTS > 4) begin : g_bad_layouts
        $fatal(1, "dau_row_unpack: LAYOUTS must be 1 to 4");
    end
    // FOUR widened fields core the 128-bit quad row, so four of them must fit
    // it and lie on its lane grid
    if (FIELD_BITS < 8 || FIELD_BITS > 32 || (128 % FIELD_BITS) != 0) begin : g_field_width_check
        $error("FIELD_WIDTH must divide 128 and lie in [8, 32]");
    end
    // A TYPE IS NOT A CAPABILITY. This core builds a value by shifting,
    // masking and replicating a sign bit -- it cannot produce an exponent and
    // a mantissa, so a float type here would name something the datapath
    // never emits. Refuse it at elaboration.
    if (FIELD_IS_FLOAT != 0) begin : g_field_float_check
        $error("FIELD_WIDTH must not name a floating-point type: this core bit-extracts and sign-extends integers");
    end

    typedef enum logic [1:0] {
        S_RUN,       // accept packed rows (batch config latches on the first)
        S_DISCARD,   // bad config: consume the batch to input_last
        S_ERR_DRAIN, // hold input closed until the in-flight output beat drains
        S_STATUS     // hold the ERR_CONFIG close-out until accepted
    } state_t;

    typedef enum logic [1:0] {
        EMIT_IDLE,
        EMIT_W0,
        EMIT_W1
    } emit_t;

    state_t state;
    emit_t  emit_state;

    // the batch's mode and layout choice, sampled at the first row so a
    // mid-batch change cannot re-slice the packed rows or flip the framing
    logic       batch_open;
    logic       active_bypass;
    logic [1:0] active_layout;
    // bypass two-word row phase: 0 = the next accepted word starts a row (w0),
    // 1 = the next completes it (w1). input_last is only legal at phase 1.
    logic       bypass_phase;

    // one held quad row per slot; at SLOTS == 1 this is the classic
    // {w1, w0} pair, so the 64-bit two-beat path reads its halves
    logic [127:0] emit_row [SLOTS];
    logic         emit_last;

    logic input_fire;
    logic output_fire;
    logic emit_final;
    logic emit_free;
    logic emit_busy;
    logic bypass_pass;
    logic first_row;
    logic config_ok;
    logic eff_bypass;
    logic [1:0] eff_layout;

    // the widened quad row per input slot, combinational
    logic [127:0] row_out [SLOTS];

    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    // the emit engine frees on the accepted final beat of a row (its second
    // 64-bit beat, or its single 128-bit beat when WIDE)
    assign emit_final = WIDE ? (emit_state == EMIT_W0) : (emit_state == EMIT_W1);
    assign emit_free = (emit_state == EMIT_IDLE) || (emit_final && output_fire);
    assign emit_busy = emit_state != EMIT_IDLE;

    // the 64-bit BYPASS passthrough is a true input->output wire (zero added
    // latency), engaged only in a bypass batch and only while the unpack emit
    // engine is idle so a prior unpack batch's in-flight tail is never
    // overtaken across a mode change. A wide output goes through the emit
    // engine instead (g_out_wide).
    assign bypass_pass = eff_bypass && (state == S_RUN) && !emit_busy;
    // WIDE: the output beat a completing bypass word makes
    logic [128*SLOTS-1:0] bypass_beat;

    // UNPACK (S_RUN): loading the emit engine needs it free (or freeing) that
    // cycle. BYPASS (S_RUN): a passthrough word waits on the downstream, but a
    // torn w0 is accepted-and-dropped regardless of output_ready (it is not
    // forwarded, so gating it on the sink would deadlock). Held off until any
    // prior unpack tail has drained. S_DISCARD drains a bad-config batch
    // (unpack only). The check depends only on input_last framing, never the
    // payload.
    if (WIDE) begin : g_out_wide
        // 128-bit quad stream: the emit engine holds one whole row per beat.
        // BYPASS gearboxes the two-word quad input: a w0 (phase 0) is latched
        // without touching the sink (a torn w0 — input_last at phase 0 — is
        // likewise accepted-and-dropped, never forwarded); the beat {w1, w0}
        // is loaded into the emit engine on its w1 cycle and leaves from the
        // held rows one cycle later, as an unpacked beat does. The output is
        // registered in both modes: a design that drives cfg_bypass from a
        // register (the LOAD phase of a two-phase job) would otherwise have
        // a path from the reader's FIFO through this core into every lane's
        // first stage (1.2 ns short of 150 MHz on a K325T). bypass_w0 needs
        // no reset: phase discipline guarantees a row's w0 is latched before
        // its w1 cycle reads it.
        // 2*IN_WIDTH == OUT_WIDTH at every SLOTS, so the bypass gearbox holds
        // exactly the first half of an output beat
        logic [IN_WIDTH-1:0] bypass_w0;
        logic [OUT_WIDTH-1:0] emit_beat;
        always_comb begin
            for (int s = 0; s < SLOTS; s++) begin
                emit_beat[128*s +: 128] = emit_row[s];
            end
        end
        always_ff @(posedge clk) begin
            if (input_fire && (state == S_RUN) && eff_bypass && !bypass_phase) begin
                bypass_w0 <= input_data;
            end
        end
        // At SLOTS == 1 an input beat is HALF a quad row, so input_last at
        // phase 0 is a genuinely torn row. At SLOTS > 1 the beat holds
        // SLOTS/2 WHOLE quad rows, so a phase-0 last is a legitimate SHORT
        // FINAL BEAT -- a batch with an odd number of quad rows ends exactly
        // there -- and it is emitted with the unfilled upper half as PAD.
        // Treating it as torn would reject well-formed streams.
        wire bypass_short_last = (SLOTS > 1) && input_last && !bypass_phase;
        // a bypass word waits for the emit engine as an unpacked row does: a
        // word that completes a beat loads it, and no word of a bypass batch
        // is taken while a prior batch's beat is still held
        assign input_ready = (state == S_DISCARD) ? 1'b1
            : (state != S_RUN)                    ? 1'b0
                                                  : emit_free;
        assign bypass_beat = bypass_short_last ? {{IN_WIDTH{1'b1}}, input_data} : {input_data, bypass_w0};
        // the beat comes from the held rows alone in both modes, so the input
        // word has no combinational path to the output and on into the lanes
        assign output_valid = emit_busy;
        assign output_data = emit_beat;
        assign output_last = emit_last;
    end else begin : g_out_narrow
        assign bypass_beat = '0;
        // the emit engine owns the output whenever it holds a beat; otherwise a
        // bypass batch drives the output straight from the input word (zero
        // added latency), suppressing only a torn w0. A torn bypass row is
        // input_last on a w0 (phase 0): it is never forwarded (dropped like the
        // other quad-row cores) and never tagged last — the batch is
        // invalidated with ERR_STREAM instead.
        logic bypass_torn;
        assign bypass_torn = bypass_pass && input_last && !bypass_phase;
        assign input_ready = (state == S_DISCARD) ? 1'b1
            : (state != S_RUN)                    ? 1'b0
            : eff_bypass                          ? (!emit_busy && (output_ready || bypass_torn))
                                                  : emit_free;
        assign output_valid = emit_busy || (bypass_pass && input_valid && !bypass_torn);
        assign output_data = emit_busy ? ((emit_state == EMIT_W0) ? emit_row[0][63:0] : emit_row[0][127:64]) : input_data;
        assign output_last = emit_busy ? ((emit_state == EMIT_W1) && emit_last) : (bypass_pass && input_last && bypass_phase);
    end

    assign first_row = !batch_open;
    assign eff_bypass = first_row ? cfg_bypass : active_bypass;
    assign eff_layout = first_row ? cfg_layout : active_layout;

    // config precedence: a descriptor with width 0, width > FIELD_BITS, or a
    // field running past bit 64 is invalid (checked at the first row)
    function automatic logic field_cfg_ok(input logic [5:0] offset, input logic [5:0] width);
        begin
            field_cfg_ok = (width >= 6'd1) && (width <= 6'(FIELD_BITS)) && (({1'b0, offset} + {1'b0, width}) <= 7'd64);
        end
    endfunction

    // At SLOTS > 1 the all-ones packed word is the reserved ragged-tail PAD.
    // A layout whose fields can COVER all 64 bits could therefore produce a
    // legitimate row indistinguishable from a pad -- four unsigned 16-bit
    // fields all at max is exactly all-ones -- and that row would be dropped
    // by the wide cores downstream. Worse, the same input would unpack
    // normally at SLOTS == 1, so the ANSWER WOULD DEPEND ON OUT_WIDTH.
    //
    // Requiring a spare bit makes the sentinel unreachable by construction
    // rather than by convention. Every real packing has room (the SF1 q6
    // layout is 56 bits, q1 is 41); a layout that genuinely needs all 64 is
    // rejected as a bad config rather than silently losing a row.
    // COVERAGE, not a width sum: field descriptors are not required to be
    // disjoint (an overlapping pair reading the same bits into two output
    // fields is legal and benched), so summing widths over-rejects a layout
    // whose union still leaves bits free — and an over-rejection is itself an
    // OUT_WIDTH-dependent behaviour difference, the very thing being fixed.
    function automatic logic [63:0] field_mask(input logic [5:0] offset, input logic [5:0] width);
        begin
            field_mask = ((64'd1 << width) - 64'd1) << offset;
        end
    endfunction

    // each layout's descriptors are checked on their own; a batch's config is
    // good when cfg_layout names a layout and that layout is good
    logic [LAYOUTS-1:0] layout_ok;
    for (genvar l = 0; l < LAYOUTS; l++) begin : g_layout_ok
        wire [63:0] packed_bits_covered = field_mask(cfg_field0_offset[6*l +: 6], cfg_field0_width[6*l +: 6])
            | field_mask(cfg_field1_offset[6*l +: 6], cfg_field1_width[6*l +: 6])
            | field_mask(cfg_field2_offset[6*l +: 6], cfg_field2_width[6*l +: 6])
            | field_mask(cfg_field3_offset[6*l +: 6], cfg_field3_width[6*l +: 6]);
        wire pad_is_unreachable = (SLOTS == 1) || (packed_bits_covered != {64{1'b1}});
        assign layout_ok[l] = field_cfg_ok(cfg_field0_offset[6*l +: 6], cfg_field0_width[6*l +: 6])
            && field_cfg_ok(cfg_field1_offset[6*l +: 6], cfg_field1_width[6*l +: 6])
            && field_cfg_ok(cfg_field2_offset[6*l +: 6], cfg_field2_width[6*l +: 6])
            && field_cfg_ok(cfg_field3_offset[6*l +: 6], cfg_field3_width[6*l +: 6])
            && pad_is_unreachable;
    end
    always_comb begin
        config_ok = 1'b0;
        for (int l = 0; l < LAYOUTS; l++) begin
            if (cfg_layout == 2'(l)) begin
                config_ok = layout_ok[l];
            end
        end
    end

    // barrel-extract one field to LSB, mask to width, then sign/zero-extend to
    // the element type (the exact pattern a downstream signed compare reads back)
    function automatic logic [FIELD_BITS-1:0] extract_field(
        input logic [63:0] packed_row,
        input logic [5:0]  offset,
        input logic [5:0]  width,
        input logic        signed_ext
    );
        logic [63:0] shifted;
        logic [FIELD_BITS-1:0] mask;
        logic        sign_bit;
        logic [FIELD_BITS-1:0] raw;
        begin
            shifted = packed_row >> offset;
            // width low bits set (width in [1,FIELD_BITS]; width==FIELD_BITS => all ones)
            mask = (width >= 6'(FIELD_BITS)) ? {FIELD_BITS{1'b1}} : FIELD_BITS'((FIELD_BITS'(1) << width) - FIELD_BITS'(1));
            raw = shifted[FIELD_BITS-1:0] & mask;
            sign_bit = shifted[width - 6'd1];     // the field's top bit
            if (signed_ext && sign_bit) begin
                extract_field = raw | ~mask;
            end else begin
                extract_field = raw;
            end
        end
    endfunction

    // one widener per slot: w0 = {value, key}, w1 = {aux1, aux0}. A reserved
    // all-ones packed word is a ragged-tail pad and passes through as the
    // reserved PAD row instead of being sliced (SLOTS > 1 only — at SLOTS == 1
    // a beat is always exactly one row, so no pad can occur and the
    // silicon-proven 64/128 behaviour is untouched).
    for (genvar s = 0; s < SLOTS; s++) begin : g_slot
        wire [63:0] packed_s = input_data[64*s +: 64];
        wire        is_pad   = (SLOTS > 1) && (packed_s == PAD_PACKED);
        // the row in each layout, read straight off the descriptor ports: with
        // the ports bound to constants each is wiring. The four lanes occupy
        // the low 4*FIELD_BITS of the quad row; a type narrower than the row's
        // quarter leaves the rest zero
        logic [127:0] row_in_layout [LAYOUTS];
        for (genvar l = 0; l < LAYOUTS; l++) begin : g_layout
            assign row_in_layout[l] = 128'({
                extract_field(packed_s, cfg_field3_offset[6*l +: 6], cfg_field3_width[6*l +: 6], cfg_field3_signed[l]),
                extract_field(packed_s, cfg_field2_offset[6*l +: 6], cfg_field2_width[6*l +: 6], cfg_field2_signed[l]),
                extract_field(packed_s, cfg_field1_offset[6*l +: 6], cfg_field1_width[6*l +: 6], cfg_field1_signed[l]),
                extract_field(packed_s, cfg_field0_offset[6*l +: 6], cfg_field0_width[6*l +: 6], cfg_field0_signed[l])
            });
        end
        // a cfg_layout that names no layout is a bad config, whose rows are
        // never emitted, so layout 0 stands in for it here
        always_comb begin
            row_out[s] = row_in_layout[0];
            for (int l = 1; l < LAYOUTS; l++) begin
                if (eff_layout == 2'(l)) begin
                    row_out[s] = row_in_layout[l];
                end
            end
            if (is_pad) begin
                row_out[s] = PAD_ROW;
            end
        end
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            reset_state();
        end else begin
            case (emit_state)
                EMIT_W0: begin
                    if (output_fire) begin
                        // WIDE: the single 128-bit beat was the whole row
                        emit_state <= WIDE ? EMIT_IDLE : EMIT_W1;
                    end
                end
                EMIT_W1: begin
                    if (output_fire) begin
                        emit_state <= EMIT_IDLE;
                    end
                end
                default: ;
            endcase

            case (state)
                S_RUN: begin
                    if (input_fire) begin
                        if (first_row) begin
                            batch_open <= 1'b1;
                            active_bypass <= cfg_bypass;
                            active_layout <= cfg_layout;
                        end
                        if (eff_bypass) begin
                            // BYPASS: at 64 bits out the accepted word is
                            // forwarded byte-identically on the output THIS
                            // cycle (input_fire == output_fire) and nothing
                            // loads the emit engine; a wide output loads the
                            // engine with each completed beat. Two words per
                            // row, batch-last on the row's w1. Field
                            // descriptors are unused.
                            if (WIDE && (bypass_phase || (input_last && (SLOTS > 1)))) begin
                                for (int s = 0; s < SLOTS; s++) begin
                                    emit_row[s] <= bypass_beat[128*s +: 128];
                                end
                                emit_last <= input_last;
                                emit_state <= EMIT_W0;
                            end
                            if (input_last && (bypass_phase || (SLOTS > 1))) begin
                                // last on a w1, or -- at SLOTS > 1, where an
                                // input beat is whole quad rows -- a short
                                // final beat on phase 0, emitted PAD-filled.
                                // Either way a well-framed batch: silent
                                // success (the downstream core closes out)
                                bypass_phase <= 1'b0;
                                batch_open <= 1'b0;
                            end else if (input_last) begin
                                // torn row: last on a w0 at SLOTS == 1, where
                                // a beat really is half a quad row. The emit
                                // engine is idle in bypass (the accept gate
                                // requires it), so there is no in-flight beat
                                // to drain — raise ERR_STREAM directly.
                                raise_error(ERR_STREAM);
                            end else begin
                                bypass_phase <= ~bypass_phase;
                            end
                        end else if (first_row && !config_ok) begin
                            // config precedence over stream shape: drain the
                            // batch, then CONFIG (never emit a mis-sliced row)
                            if (input_last) begin
                                if (emit_state == EMIT_IDLE) begin
                                    raise_error(ERR_CONFIG);
                                end else begin
                                    batch_open <= 1'b0;
                                    state <= S_ERR_DRAIN;
                                end
                            end else begin
                                state <= S_DISCARD;
                            end
                        end else begin
                            // widen this packed row and emit its quad-row pair
                            start_emit(input_last);
                            if (input_last) begin
                                // silent success: the downstream core closes out
                                batch_open <= 1'b0;
                            end
                        end
                    end
                end
                S_DISCARD: begin
                    if (input_fire && input_last) begin
                        if (emit_state == EMIT_IDLE) begin
                            raise_error(ERR_CONFIG);
                        end else begin
                            state <= S_ERR_DRAIN;
                        end
                    end
                end
                S_ERR_DRAIN: begin
                    // hold input closed until the in-flight output beat has
                    // drained, then raise the config-error close-out
                    if (emit_state == EMIT_IDLE) begin
                        raise_error(ERR_CONFIG);
                    end
                end
                S_STATUS: begin
                    if (status_valid && status_ready) begin
                        status_valid <= 1'b0;
                        status_error <= 1'b0;
                        status_error_code <= 8'd0;
                        state <= S_RUN;
                    end
                end
                default: begin
                    reset_state();
                end
            endcase
        end
    end

    task automatic start_emit(input logic last_row);
        begin
            for (int s = 0; s < SLOTS; s++) begin
                emit_row[s] <= row_out[s];
            end
            emit_last <= last_row;
            emit_state <= EMIT_W0;
        end
    endtask

    task automatic raise_error(input logic [7:0] code);
        begin
            batch_open <= 1'b0;
            bypass_phase <= 1'b0;
            status_valid <= 1'b1;
            status_error <= 1'b1;
            status_error_code <= code;
            state <= S_STATUS;
        end
    endtask

    task automatic reset_state;
        begin
            state <= S_RUN;
            emit_state <= EMIT_IDLE;
            batch_open <= 1'b0;
            active_bypass <= 1'b0;
            active_layout <= 2'd0;
            bypass_phase <= 1'b0;
            for (int s = 0; s < SLOTS; s++) begin
                emit_row[s] <= 128'd0;
            end
            emit_last <= 1'b0;
            status_valid <= 1'b0;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
        end
    endtask
endmodule

`default_nettype wire
