`default_nettype none

// Market-feature map core (the `derive` stage of the temporal workflow): a
// per-row map from an aligned market row to its derived features — midpoint,
// spread, trade sign, signed volume, and dollar volume (the VWAP numerator),
// optionally followed by two spread products. One output record per input
// row; matches dau_core.temporal.market_features bit-for-bit. In the fused
// datapath this sits between the as-of core and the bar core (a chain stage);
// its signed volume is the value the bar core accumulates.
//
// Input: the as-of market row, four 64-bit words (a row is atomic; input_last
// is only legal on r3):
//   r0 = time[63:0]                 (signed INT64)
//   r1 = {price[31:0], symbol[31:0]}
//   r2 = {ask[31:0], bid[31:0]}
//   r3 = {32'd0, size[31:0]}
//
// Output: an OUTPUT_WORDS-word feature record:
//   o0 = time[63:0]
//   o1 = {price[31:0], symbol[31:0]}
//   o2 = {trade_sign[31:0], midpoint[31:0]}   midpoint = (bid+ask)>>1; sign +1/-1/0
//   o3 = {32'd0, size[31:0]}
//   o4 = spread[63:0]                          ask - bid (INT64; the int32 range can overflow)
//   o5 = signed_volume[63:0]                   trade_sign * size (INT64)
//   o6 = dollar_volume[63:0]                   price * size (INT64)
// and at OUTPUT_WORDS = 9:
//   o7 = effective_spread[63:0]                trade_sign * (2*price - bid - ask) * size (INT64)
//   o8 = quoted_spread[63:0]                   (ask - bid) * size (INT64)
//
// SIGN_RULE selects trade_sign:
//   0  quote rule against the floored midpoint: +1 above, -1 below, 0 at it.
//   1  Lee-Ready: 2*price against bid+ask exactly, the tick test on a tie. The
//      tick test is the sign of the last nonzero price change within the
//      symbol; a symbol's rows before its first change get 0. The stream must
//      be symbol-grouped (the as-of core emits it so); tick state resets on a
//      symbol change and at every batch.
//
// A row is collected while the previous one emits, so the core sustains one
// row per OUTPUT_WORDS cycles. The products run in a free-running pipeline off
// the emitting row and settle before their words are reached.
//
// A row torn by input_last before its fourth word is ERR_STREAM, reported once
// the rows ahead of it have emitted.
module dau_market_feature #(
    parameter int SIGN_RULE = 0,
    parameter int OUTPUT_WORDS = 7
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
    output logic [63:0]      feature_count
);
    localparam logic [7:0] ERR_STREAM = 8'd2;
    localparam bit LEE_READY = (SIGN_RULE == 1);

    if (SIGN_RULE != 0 && SIGN_RULE != 1) begin : g_sign_rule
        $error("SIGN_RULE must be 0 (floored midpoint) or 1 (Lee-Ready)");
    end
    if (OUTPUT_WORDS != 7 && OUTPUT_WORDS != 9) begin : g_output_words
        $error("OUTPUT_WORDS must be 7, or 9 to append the spread products");
    end

    // ingest buffer: the row being collected
    logic [1:0]         in_word;
    logic               in_full;    // a whole row waits for the emitter
    logic               in_closed;  // the batch ended (last row or torn row); input waits for status
    logic               in_torn;
    logic signed [63:0] in_time;
    logic signed [31:0] in_symbol;
    logic signed [31:0] in_price;
    logic signed [31:0] in_bid;
    logic signed [31:0] in_ask;
    logic signed [31:0] in_size;
    logic signed [32:0] in_quote_sum;   // bid + ask, 33-bit: two int32 quotes can exceed int32
    logic signed [1:0]  in_quote_sign;  // quote rule, registered on r3
    logic               in_last;

    // emitter: the row whose words are going out
    logic               e_busy;
    logic [3:0]         e_word;  // next word to register, 1..OUTPUT_WORDS-1 (o0 goes out on load)
    logic signed [31:0] e_symbol;
    logic signed [31:0] e_price;
    logic signed [31:0] e_bid;
    logic signed [31:0] e_ask;
    logic signed [31:0] e_size;
    logic signed [32:0] e_quote_sum;
    logic signed [1:0]  e_sign;
    logic               e_last;
    logic [63:0]        e_word_data;

    // tick-test state (SIGN_RULE 1): the previous row's symbol, price and sign
    logic               t_valid;
    logic signed [31:0] t_symbol;
    logic signed [31:0] t_price;
    logic signed [1:0]  t_sign;

    // free-running feature pipeline off the emitter row (no enable, no reset)
    logic signed [63:0] s_spread;
    logic signed [63:0] s_signed_volume;
    logic signed [32:0] s_signed_size;   // trade_sign * size: 33-bit, -(-2**31) needs it
    logic signed [33:0] s_offset;        // 2*price - bid - ask: 34-bit
    logic signed [32:0] s_quote_width;   // ask - bid: 33-bit
    logic signed [63:0] m_dollar;
    logic signed [63:0] m_effective;
    logic signed [63:0] m_quoted;
    logic signed [63:0] p_dollar;
    logic signed [63:0] p_effective;
    logic signed [63:0] p_quoted;

    logic input_fire;
    logic output_fire;
    logic status_fire;
    logic out_free;

    logic signed [31:0] beat_lo;
    logic signed [31:0] beat_hi;

    logic signed [33:0] quote_ref;
    logic signed [33:0] twice_price;
    logic signed [1:0]  tick;
    logic signed [1:0]  load_sign;

    assign input_ready = !in_full && !in_closed && !status_valid;
    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    assign status_fire = status_valid && status_ready;
    assign out_free = !output_valid || output_ready;

    assign beat_lo = signed'(input_data[31:0]);
    assign beat_hi = signed'(input_data[63:32]);

    // quote rule as 2*price against a quote reference: the exact bid+ask
    // (Lee-Ready), or twice the floored midpoint, which is bid+ask with its
    // low bit cleared (price > floor(sum/2) iff 2*price > 2*floor(sum/2))
    assign twice_price = 34'(in_price) <<< 1;
    assign quote_ref = LEE_READY ? 34'(in_quote_sum) : 34'(signed'({in_quote_sum[32:1], 1'b0}));

    // tick test: 0 on a new symbol, the direction of a price change, else held
    assign tick = (!t_valid || in_symbol != t_symbol) ? 2'sd0
        : (in_price > t_price) ? 2'sd1 : (in_price < t_price) ? -2'sd1 : t_sign;
    assign load_sign = (LEE_READY && in_quote_sign == 2'sd0) ? tick : in_quote_sign;

    always_comb begin
        case (e_word)
            4'd1: e_word_data = {e_price, e_symbol};
            4'd2: e_word_data = {{30{e_sign[1]}}, e_sign, e_quote_sum[32:1]};
            4'd3: e_word_data = {32'd0, e_size};
            4'd4: e_word_data = s_spread;
            4'd5: e_word_data = s_signed_volume;
            4'd6: e_word_data = p_dollar;
            4'd7: e_word_data = p_effective;
            4'd8: e_word_data = p_quoted;
            default: e_word_data = 64'd0;
        endcase
    end

    // Loaded at edge k, the emitter registers word j no earlier than edge k+j:
    // s_* settle at k+1, p_dollar at k+2, p_effective/p_quoted at k+3, all
    // before word 4. The multiplies are registered twice (DSP M and P).
    always_ff @(posedge clk) begin
        s_spread <= 64'(e_ask) - 64'(e_bid);
        s_signed_volume <= (e_sign == 2'sd1) ? 64'(e_size) : (e_sign == -2'sd1) ? -64'(e_size) : 64'sd0;
        s_signed_size <= (e_sign == 2'sd1) ? 33'(e_size) : (e_sign == -2'sd1) ? -33'(e_size) : 33'sd0;
        s_offset <= (34'(e_price) <<< 1) - 34'(e_quote_sum);
        s_quote_width <= 33'(e_ask) - 33'(e_bid);
        m_dollar <= e_price * e_size;
        m_effective <= s_offset * s_signed_size;
        m_quoted <= s_quote_width * e_size;
        p_dollar <= m_dollar;
        p_effective <= m_effective;
        p_quoted <= m_quoted;
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            reset_stream_state();
        end else begin
            if (output_fire) begin
                output_valid <= 1'b0;
            end
            if (input_fire) begin
                case (in_word)
                    2'd0: begin
                        if (input_last) begin
                            tear();
                        end else begin
                            in_time <= signed'(input_data);
                            in_word <= 2'd1;
                        end
                    end
                    2'd1: begin
                        if (input_last) begin
                            tear();
                        end else begin
                            in_symbol <= beat_lo;
                            in_price <= beat_hi;
                            in_word <= 2'd2;
                        end
                    end
                    2'd2: begin
                        if (input_last) begin
                            tear();
                        end else begin
                            in_bid <= beat_lo;
                            in_ask <= beat_hi;
                            in_quote_sum <= 33'(beat_lo) + 33'(beat_hi);
                            in_word <= 2'd3;
                        end
                    end
                    default: begin
                        in_size <= beat_lo;
                        in_quote_sign <= (twice_price > quote_ref) ? 2'sd1 : (twice_price < quote_ref) ? -2'sd1 : 2'sd0;
                        in_last <= input_last;
                        in_closed <= input_last;
                        in_full <= 1'b1;
                        in_word <= 2'd0;
                    end
                endcase
            end
            if (out_free) begin
                if (e_busy) begin
                    output_valid <= 1'b1;
                    output_data <= e_word_data;
                    if (e_word == 4'(OUTPUT_WORDS - 1)) begin
                        output_last <= e_last;
                        feature_count <= feature_count + 64'd1;
                        e_busy <= 1'b0;
                    end else begin
                        output_last <= 1'b0;
                        e_word <= e_word + 4'd1;
                    end
                end else if (in_full) begin
                    e_symbol <= in_symbol;
                    e_price <= in_price;
                    e_bid <= in_bid;
                    e_ask <= in_ask;
                    e_size <= in_size;
                    e_quote_sum <= in_quote_sum;
                    e_sign <= load_sign;
                    e_last <= in_last;
                    t_valid <= 1'b1;
                    t_symbol <= in_symbol;
                    t_price <= in_price;
                    t_sign <= tick;
                    output_valid <= 1'b1;
                    output_data <= unsigned'(in_time);
                    output_last <= 1'b0;
                    e_busy <= 1'b1;
                    e_word <= 4'd1;
                    in_full <= 1'b0;
                end else if (in_closed && !status_valid) begin
                    status_valid <= 1'b1;
                    status_error <= in_torn;
                    status_error_code <= in_torn ? ERR_STREAM : 8'd0;
                end
            end
            if (status_fire) begin
                reset_stream_state();
            end
        end
    end

    task automatic tear;
        begin
            in_closed <= 1'b1;
            in_torn <= 1'b1;
            in_word <= 2'd0;
        end
    endtask

    // control state only: data registers are written before they are read
    task automatic reset_stream_state;
        begin
            in_word <= 2'd0;
            in_full <= 1'b0;
            in_closed <= 1'b0;
            in_torn <= 1'b0;
            e_busy <= 1'b0;
            e_word <= 4'd1;
            t_valid <= 1'b0;
            feature_count <= 64'd0;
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
