`default_nettype none

// AXI4 read master streaming CURSORS runs of 16-byte quad rows at once: each
// cursor is loaded with where its run starts and how many rows it has, and
// delivers those rows one at a time on its own stream, with row_last on the
// last. It is the read side of a merge pass, where every input of the merge
// tree reads its own run from the same memory.
//
// One read channel serves every cursor. A cursor asks for a burst while its
// buffer has room for one more beyond what is already on its way, and the
// requests are granted in turn, so a cursor that is being drained alone (the
// merge of runs that do not interleave) is refilled as fast as the channel
// allows while the others sit full. A grant is chosen in one cycle and its
// burst issued in the next, so at most every other cycle starts a burst:
// BURST_BEATS beats of rows against the one row a cycle the cursors are
// drained at. Several bursts are in flight at once;
// the read data comes back in the order asked for and a queue of who asked
// routes each beat to its cursor's buffer. Room is reserved when a burst is
// issued, so rready never falls.
//
// A beat carries DATA_WIDTH/128 rows. A run starts on a beat boundary and
// its last beat may hold rows beyond the run, which are not delivered. A
// burst stops at the next multiple of BURST_BEATS beats, so it never crosses
// a 4 KiB boundary while BURST_BEATS beats divide 4 KiB. A cursor loaded
// with no rows delivers one all-ones PAD row with row_last: the run that has
// no rows, as dau_run_merge_tree takes it.
module dau_axi_run_reader #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned DATA_WIDTH = 512,  // 128, 256 or 512
    parameter int unsigned CURSORS = 8,
    parameter int unsigned BURST_BEATS = 4,   // a power of two, at least 2
    parameter int unsigned FIFO_BEATS = 16    // a power of two, at least twice BURST_BEATS
) (
    input  wire logic                   clk,
    input  wire logic                   rst,

    // load one idle cursor
    input  wire logic                   load_valid,
    input  wire logic [CURSOR_BITS-1:0] load_cursor,
    input  wire logic [ADDR_WIDTH-1:0]  load_address,
    input  wire logic [31:0]            load_rows,
    // a cursor that has delivered its run and can be loaded again
    output logic [CURSORS-1:0]          cursor_idle,
    // a read response that was not OKAY, until reset
    output logic                        error,

    output logic [ADDR_WIDTH-1:0]       m_axi_araddr,
    output logic [7:0]                  m_axi_arlen,
    output logic [2:0]                  m_axi_arsize,
    output logic [1:0]                  m_axi_arburst,
    output logic                        m_axi_arvalid,
    input  wire logic                   m_axi_arready,
    input  wire logic [DATA_WIDTH-1:0]  m_axi_rdata,
    input  wire logic [1:0]             m_axi_rresp,
    input  wire logic                   m_axi_rlast,
    input  wire logic                   m_axi_rvalid,
    output logic                        m_axi_rready,

    output logic [CURSORS-1:0]          row_valid,
    input  wire logic [CURSORS-1:0]     row_ready,
    output logic [CURSORS*128-1:0]      row_data,
    output logic [CURSORS-1:0]          row_last
);
    localparam int unsigned ROW_BITS = 128;
    localparam int unsigned CURSOR_BITS = (CURSORS <= 1) ? 1 : $clog2(CURSORS);
    localparam int unsigned BEAT_ROWS = DATA_WIDTH / ROW_BITS;
    localparam int unsigned SLOT_BITS = (BEAT_ROWS <= 1) ? 1 : $clog2(BEAT_ROWS);
    localparam int unsigned BYTE_SHIFT = $clog2(DATA_WIDTH / 8);
    localparam int unsigned BURST_BITS = $clog2(BURST_BEATS);
    localparam int unsigned FIFO_BITS = $clog2(FIFO_BEATS);
    // bursts asked for and not yet wholly returned
    localparam int unsigned QUEUE_DEPTH = 16;
    localparam int unsigned QUEUE_BITS = $clog2(QUEUE_DEPTH);
    localparam logic [ROW_BITS-1:0] PAD_ROW = {ROW_BITS{1'b1}};

    if (!(DATA_WIDTH inside {128, 256, 512})) begin : g_data_width_check
        $error("DATA_WIDTH must be 128, 256 or 512");
    end
    if (BURST_BEATS < 2 || (BURST_BEATS & (BURST_BEATS - 1)) != 0) begin : g_burst_check
        $error("BURST_BEATS must be a power of two, at least 2");
    end
    if ((FIFO_BEATS & (FIFO_BEATS - 1)) != 0 || FIFO_BEATS < 2 * BURST_BEATS) begin : g_fifo_check
        $error("FIFO_BEATS must be a power of two, at least twice BURST_BEATS");
    end

    assign m_axi_arsize = 3'(BYTE_SHIFT);
    assign m_axi_arburst = 2'b01;  // INCR
    assign m_axi_rready = 1'b1;    // room was reserved when the burst was issued

    // what each cursor has left
    logic [ADDR_WIDTH-1:0] next_address [CURSORS];   // of the next beat to ask for
    logic [31:0]           beats_to_ask [CURSORS];
    logic [31:0]           rows_left [CURSORS];      // not yet delivered
    logic                  empty_run [CURSORS];      // a PAD is owed
    logic [SLOT_BITS-1:0]  slot [CURSORS];           // the next row of the head beat
    // beats in the buffer, and those plus the ones on their way
    logic [FIFO_BITS:0]    stored [CURSORS];
    logic [FIFO_BITS:0]    reserved [CURSORS];
    logic [FIFO_BITS-1:0]  write_at [CURSORS];
    logic [FIFO_BITS-1:0]  read_at [CURSORS];

    // the bursts in flight, oldest first: whose they are
    logic [CURSOR_BITS-1:0] queue_cursor [QUEUE_DEPTH];
    logic [QUEUE_BITS-1:0]  queue_write;
    logic [QUEUE_BITS-1:0]  queue_read;
    logic [QUEUE_BITS:0]    queue_count;

    // the cursor chosen for the next burst, in turn from the one after the
    // last granted; chosen in one cycle, issued from the register in the next
    logic [CURSORS-1:0]     request;
    logic                   pick_valid;
    logic [CURSOR_BITS-1:0] pick_index;
    logic                   grant_valid;
    logic [CURSOR_BITS-1:0] grant_index;
    logic [CURSOR_BITS-1:0] turn;
    logic [BURST_BITS:0]    grant_beats;
    logic [ADDR_WIDTH-1:0]  grant_address;

    always_comb begin
        for (int unsigned c = 0; c < CURSORS; c++) begin
            request[c] = (beats_to_ask[c] != 32'd0) && ((32'(reserved[c]) + BURST_BEATS) <= FIFO_BEATS);
        end
        pick_valid = 1'b0;
        pick_index = '0;
        // the first asking cursor at or after `turn`, else the first of all
        for (int unsigned offset = 0; offset < CURSORS; offset++) begin
            automatic int unsigned c = (32'(turn) + (CURSORS - 1 - offset)) % CURSORS;
            if (request[c]) begin
                pick_valid = 1'b1;
                pick_index = CURSOR_BITS'(c);
            end
        end
        grant_address = next_address[grant_index];
        // up to the next multiple of BURST_BEATS beats, or what is left
        grant_beats = (BURST_BITS+1)'(BURST_BEATS) - (BURST_BITS+1)'(grant_address[BYTE_SHIFT +: BURST_BITS]);
        if (beats_to_ask[grant_index] < 32'(grant_beats)) grant_beats = (BURST_BITS+1)'(beats_to_ask[grant_index]);
    end

    // a granted cursor still has beats to ask for and the room it asked with:
    // only its own burst takes either away
    wire issue = grant_valid && (!m_axi_arvalid || m_axi_arready) && (queue_count != (QUEUE_BITS+1)'(QUEUE_DEPTH));
    wire beat_fire = m_axi_rvalid && m_axi_rready;
    wire [CURSOR_BITS-1:0] beat_cursor = queue_cursor[queue_read];

    // the row each cursor offers
    logic [CURSORS-1:0] take_row;
    logic [CURSORS-1:0] take_beat;
    for (genvar c = 0; c < CURSORS; c++) begin : g_cursor
        // the beats on hand, written by the read channel and read as they stand
        logic [DATA_WIDTH-1:0] buffer [FIFO_BEATS];
        wire [DATA_WIDTH-1:0] head = buffer[read_at[c]];
        wire has_row = (stored[c] != '0) && (rows_left[c] != 32'd0);

        assign row_valid[c] = empty_run[c] || has_row;
        assign row_data[ROW_BITS*c +: ROW_BITS] = empty_run[c] ? PAD_ROW : head[ROW_BITS*slot[c] +: ROW_BITS];
        assign row_last[c] = empty_run[c] || (rows_left[c] == 32'd1);
        assign take_row[c] = row_valid[c] && row_ready[c];
        // the head beat goes with its last row, or with the run's last
        assign take_beat[c] = take_row[c] && !empty_run[c] && ((32'(slot[c]) == BEAT_ROWS - 1) || (rows_left[c] == 32'd1));
        assign cursor_idle[c] = !empty_run[c] && (rows_left[c] == 32'd0);

        always_ff @(posedge clk) begin
            if (beat_fire && (beat_cursor == CURSOR_BITS'(c))) begin
                buffer[write_at[c]] <= m_axi_rdata;
            end
        end
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            error <= 1'b0;
            m_axi_araddr <= '0;
            m_axi_arlen <= 8'd0;
            m_axi_arvalid <= 1'b0;
            queue_write <= '0;
            queue_read <= '0;
            queue_count <= '0;
            turn <= '0;
            grant_valid <= 1'b0;
            grant_index <= '0;
            for (int unsigned c = 0; c < CURSORS; c++) begin
                next_address[c] <= '0;
                beats_to_ask[c] <= 32'd0;
                rows_left[c] <= 32'd0;
                empty_run[c] <= 1'b0;
                slot[c] <= '0;
                stored[c] <= '0;
                reserved[c] <= '0;
                write_at[c] <= '0;
                read_at[c] <= '0;
            end
        end else begin
            if (m_axi_arvalid && m_axi_arready) begin
                m_axi_arvalid <= 1'b0;
            end
            if (!grant_valid) begin
                grant_valid <= pick_valid;
                grant_index <= pick_index;
            end
            if (issue) begin
                m_axi_araddr <= grant_address;
                m_axi_arlen <= 8'(grant_beats - 1'b1);
                m_axi_arvalid <= 1'b1;
                queue_cursor[queue_write] <= grant_index;
                queue_write <= queue_write + 1'b1;
                turn <= (32'(grant_index) == CURSORS - 1) ? '0 : grant_index + 1'b1;
                grant_valid <= 1'b0;
            end
            if (beat_fire && m_axi_rlast) begin
                queue_read <= queue_read + 1'b1;
            end
            queue_count <= queue_count + (QUEUE_BITS+1)'(issue) - (QUEUE_BITS+1)'(beat_fire && m_axi_rlast);
            if (beat_fire && (m_axi_rresp != 2'b00)) begin
                error <= 1'b1;
            end

            for (int unsigned c = 0; c < CURSORS; c++) begin
                automatic logic issued = issue && (grant_index == CURSOR_BITS'(c));
                automatic logic landed = beat_fire && (beat_cursor == CURSOR_BITS'(c));
                if (issued) begin
                    next_address[c] <= next_address[c] + (ADDR_WIDTH'(grant_beats) << BYTE_SHIFT);
                    beats_to_ask[c] <= beats_to_ask[c] - 32'(grant_beats);
                end
                reserved[c] <= reserved[c] + (issued ? (FIFO_BITS+1)'(grant_beats) : '0) - (FIFO_BITS+1)'(take_beat[c]);
                stored[c] <= stored[c] + (FIFO_BITS+1)'(landed) - (FIFO_BITS+1)'(take_beat[c]);
                if (landed) write_at[c] <= write_at[c] + 1'b1;
                if (take_beat[c]) begin
                    read_at[c] <= read_at[c] + 1'b1;
                    slot[c] <= '0;
                end else if (take_row[c] && !empty_run[c]) begin
                    slot[c] <= slot[c] + 1'b1;
                end
                if (take_row[c]) begin
                    if (empty_run[c]) empty_run[c] <= 1'b0;
                    else rows_left[c] <= rows_left[c] - 32'd1;
                end
                if (load_valid && (load_cursor == CURSOR_BITS'(c))) begin
                    next_address[c] <= load_address;
                    beats_to_ask[c] <= (load_rows + 32'(BEAT_ROWS - 1)) >> $clog2(BEAT_ROWS);
                    rows_left[c] <= load_rows;
                    empty_run[c] <= (load_rows == 32'd0);
                    slot[c] <= '0;
                end
            end
        end
    end
endmodule

`default_nettype wire
