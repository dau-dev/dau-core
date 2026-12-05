`default_nettype none

// AXI4 write master streaming 16-byte quad rows to a memory region: rows in
// at up to one per cycle, DATA_WIDTH/128 of them packed to a beat, written
// as INCR bursts from write_address upward. It never stops taking rows to
// write a burst: beats queue in a small buffer, a burst's address goes out
// as soon as the buffer holds a burst's worth (or the stream has ended),
// and its data follows while later rows keep arriving. dau_axi_record_writer
// collects a burst and then writes it, which is right for a lane's few
// records and halves the rate of a stream this long.
//
// row_last marks the last row. The last beat is padded with zero rows and
// the last burst is as long as what is left; done rises when every write
// response is back. write_address is beat-aligned and bursts are BURST_BEATS
// beats, so one never crosses a 4 KiB boundary while the address is aligned
// to a burst and BURST_BEATS beats divide 4 KiB.
module dau_axi_row_writer #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned DATA_WIDTH = 512,  // 128, 256 or 512
    parameter int unsigned BURST_BEATS = 16,  // a power of two
    parameter int unsigned FIFO_BEATS = 32    // a power of two, at least twice BURST_BEATS
) (
    input  wire logic                    clk,
    input  wire logic                    rst,

    input  wire logic                    start,
    input  wire logic [ADDR_WIDTH-1:0]   write_address,
    output logic                         busy,
    output logic                         done,
    // a write response that was not OKAY
    output logic                         error,
    output logic [31:0]                  rows_written,

    input  wire logic                    row_valid,
    output logic                         row_ready,
    input  wire logic [127:0]            row_data,
    input  wire logic                    row_last,

    output logic [ADDR_WIDTH-1:0]        m_axi_awaddr,
    output logic [7:0]                   m_axi_awlen,
    output logic [2:0]                   m_axi_awsize,
    output logic [1:0]                   m_axi_awburst,
    output logic                         m_axi_awvalid,
    input  wire logic                    m_axi_awready,
    output logic [DATA_WIDTH-1:0]        m_axi_wdata,
    output logic [DATA_WIDTH/8-1:0]      m_axi_wstrb,
    output logic                         m_axi_wlast,
    output logic                         m_axi_wvalid,
    input  wire logic                    m_axi_wready,
    input  wire logic [1:0]              m_axi_bresp,
    input  wire logic                    m_axi_bvalid,
    output logic                         m_axi_bready
);
    localparam int unsigned ROW_BITS = 128;
    localparam int unsigned BEAT_ROWS = DATA_WIDTH / ROW_BITS;
    localparam int unsigned SLOT_BITS = (BEAT_ROWS <= 1) ? 1 : $clog2(BEAT_ROWS);
    localparam int unsigned BYTE_SHIFT = $clog2(DATA_WIDTH / 8);
    localparam int unsigned BURST_BITS = $clog2(BURST_BEATS);
    localparam int unsigned FIFO_BITS = $clog2(FIFO_BEATS);
    // bursts whose address is out and whose data is not all sent
    localparam int unsigned QUEUE_DEPTH = 4;
    localparam int unsigned QUEUE_BITS = $clog2(QUEUE_DEPTH);

    if (!(DATA_WIDTH inside {128, 256, 512})) begin : g_data_width_check
        $error("DATA_WIDTH must be 128, 256 or 512");
    end
    if (BURST_BEATS < 2 || (BURST_BEATS & (BURST_BEATS - 1)) != 0) begin : g_burst_check
        $error("BURST_BEATS must be a power of two, at least 2");
    end
    if ((FIFO_BEATS & (FIFO_BEATS - 1)) != 0 || FIFO_BEATS < 2 * BURST_BEATS) begin : g_fifo_check
        $error("FIFO_BEATS must be a power of two, at least twice BURST_BEATS");
    end

    assign m_axi_awsize = 3'(BYTE_SHIFT);
    assign m_axi_awburst = 2'b01;  // INCR
    assign m_axi_wstrb = '1;
    assign m_axi_bready = 1'b1;

    // the beat being filled, and the beats waiting to be written
    logic [DATA_WIDTH-1:0] filling;
    logic [SLOT_BITS:0]    filled;
    logic [DATA_WIDTH-1:0] beats [FIFO_BEATS];
    logic [FIFO_BITS-1:0]  write_at;
    logic [FIFO_BITS-1:0]  read_at;
    logic [FIFO_BITS:0]    stored;
    // beats waiting that no burst's address covers yet
    logic [FIFO_BITS:0]    uncovered;
    // the stream's last row has been taken
    logic                  closing;

    logic [ADDR_WIDTH-1:0] next_address;
    logic [BURST_BITS:0]   queue_beats [QUEUE_DEPTH];
    logic [QUEUE_BITS-1:0] queue_write;
    logic [QUEUE_BITS-1:0] queue_read;
    logic [QUEUE_BITS:0]   queue_count;
    // beats of the burst at the head of the queue already sent
    logic [BURST_BITS:0]   sent;
    logic [7:0]            responses_owed;

    assign row_ready = busy && !closing && (stored != (FIFO_BITS+1)'(FIFO_BEATS));
    wire row_fire = row_valid && row_ready;
    // the beat is complete with this row, or the stream ends on it
    wire beat_done = row_fire && ((32'(filled) == BEAT_ROWS - 1) || row_last);
    logic [DATA_WIDTH-1:0] completed;
    always_comb begin
        completed = filling;
        completed[ROW_BITS*filled[SLOT_BITS-1:0] +: ROW_BITS] = row_data;
    end

    // a whole burst is waiting, or the stream has ended and the rest is
    wire [BURST_BITS:0] burst_beats = (uncovered >= (FIFO_BITS+1)'(BURST_BEATS)) ? (BURST_BITS+1)'(BURST_BEATS) : (BURST_BITS+1)'(uncovered);
    wire burst_due = (uncovered >= (FIFO_BITS+1)'(BURST_BEATS)) || (closing && (uncovered != '0));
    wire issue = busy && burst_due && (!m_axi_awvalid || m_axi_awready) && (queue_count != (QUEUE_BITS+1)'(QUEUE_DEPTH));

    wire data_fire = m_axi_wvalid && m_axi_wready;
    wire can_send = (queue_count != '0) && (stored != '0) && (!m_axi_wvalid || m_axi_wready);
    wire [BURST_BITS:0] head_beats = queue_beats[queue_read];
    wire burst_ends = can_send && ((sent + 1'b1) == head_beats);
    wire response = m_axi_bvalid && m_axi_bready;

    always_ff @(posedge clk) begin
        if (beat_done) begin
            beats[write_at] <= completed;
        end
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            busy <= 1'b0;
            done <= 1'b0;
            error <= 1'b0;
            rows_written <= 32'd0;
            filling <= '0;
            filled <= '0;
            write_at <= '0;
            read_at <= '0;
            stored <= '0;
            uncovered <= '0;
            closing <= 1'b0;
            next_address <= '0;
            queue_write <= '0;
            queue_read <= '0;
            queue_count <= '0;
            sent <= '0;
            responses_owed <= 8'd0;
            m_axi_awaddr <= '0;
            m_axi_awlen <= 8'd0;
            m_axi_awvalid <= 1'b0;
            m_axi_wdata <= '0;
            m_axi_wlast <= 1'b0;
            m_axi_wvalid <= 1'b0;
        end else if (!busy) begin
            if (start) begin
                busy <= 1'b1;
                done <= 1'b0;
                error <= 1'b0;
                rows_written <= 32'd0;
                filling <= '0;
                filled <= '0;
                closing <= 1'b0;
                next_address <= write_address;
            end
        end else begin
            if (row_fire) begin
                rows_written <= rows_written + 32'd1;
                if (row_last) closing <= 1'b1;
                if (beat_done) begin
                    filling <= '0;
                    filled <= '0;
                    write_at <= write_at + 1'b1;
                end else begin
                    filling <= completed;
                    filled <= filled + 1'b1;
                end
            end

            if (m_axi_awvalid && m_axi_awready) begin
                m_axi_awvalid <= 1'b0;
            end
            if (issue) begin
                m_axi_awaddr <= next_address;
                m_axi_awlen <= 8'(burst_beats - 1'b1);
                m_axi_awvalid <= 1'b1;
                next_address <= next_address + (ADDR_WIDTH'(burst_beats) << BYTE_SHIFT);
                queue_beats[queue_write] <= burst_beats;
                queue_write <= queue_write + 1'b1;
            end

            if (data_fire) begin
                m_axi_wvalid <= 1'b0;
                m_axi_wlast <= 1'b0;
            end
            if (can_send) begin
                m_axi_wdata <= beats[read_at];
                m_axi_wlast <= burst_ends;
                m_axi_wvalid <= 1'b1;
                read_at <= read_at + 1'b1;
                sent <= burst_ends ? '0 : sent + 1'b1;
                if (burst_ends) queue_read <= queue_read + 1'b1;
            end

            stored <= stored + (FIFO_BITS+1)'(beat_done) - (FIFO_BITS+1)'(can_send);
            uncovered <= uncovered + (FIFO_BITS+1)'(beat_done) - (issue ? (FIFO_BITS+1)'(burst_beats) : '0);
            queue_count <= queue_count + (QUEUE_BITS+1)'(issue) - (QUEUE_BITS+1)'(burst_ends);
            responses_owed <= responses_owed + 8'(issue) - 8'(response);
            if (response && (m_axi_bresp != 2'b00)) begin
                error <= 1'b1;
            end

            // every row is in a beat, every beat is sent, every burst answered
            if (closing && (stored == '0) && (uncovered == '0) && (queue_count == '0) && !m_axi_awvalid && !m_axi_wvalid
                && (responses_owed == 8'd0)) begin
                busy <= 1'b0;
                done <= 1'b1;
            end
        end
    end
endmodule

`default_nettype wire
