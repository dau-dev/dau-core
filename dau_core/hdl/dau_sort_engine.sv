`default_nettype none

`include "types.svh"

// Sort engine: sorts a table of 16-byte quad rows held in memory, ascending
// by the signed key (field 0), equal keys in table order, as merge passes
// between two regions of the same memory. Matches
// dau_core.operators.sort_bar_rows_by_key over the table.
//
// The first pass reads the table once and writes it to region A as sorted
// runs of CAPACITY rows (dau_streaming_merge_sorter). Each pass after it
// merges FAN_IN runs at a time into one (dau_run_merge_tree), every input
// reading its own run through its own cursor (dau_axi_run_reader), and
// writes the longer runs to the other region (dau_axi_row_writer). The
// passes end when one run is left; result_address says which region holds
// it. A table of at most CAPACITY rows is done after the first pass, and
// each pass after multiplies the run length by FAN_IN.
//
// Every pass moves a row per cycle, so a sort costs about row_count cycles
// times the number of passes. The table and both regions start on 4 KiB
// boundaries, and each region holds row_count rows rounded up to a beat.
module dau_sort_engine #(
    parameter int unsigned ADDR_WIDTH = 32,
    parameter int unsigned DATA_WIDTH = 512,  // the read and write beat: 128, 256 or 512
    parameter int unsigned CAPACITY = 1024,   // rows per run after the first pass
    parameter int unsigned FAN_IN = 8,        // runs merged at a time
    parameter int KEY_WIDTH = `DAU_TYPE_INT32
) (
    input  wire logic                   clk,
    input  wire logic                   rst,

    input  wire logic                   start,
    input  wire logic [ADDR_WIDTH-1:0]  table_address,
    input  wire logic [31:0]            row_count,
    input  wire logic [ADDR_WIDTH-1:0]  region_a_address,
    input  wire logic [ADDR_WIDTH-1:0]  region_b_address,
    output logic                        busy,
    output logic                        done,
    // a read or write response that was not OKAY: the result is not a sort
    output logic                        error,
    output logic [ADDR_WIDTH-1:0]       result_address,
    // passes over the rows, the first included
    output logic [7:0]                  passes,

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
    output logic [ADDR_WIDTH-1:0]       m_axi_awaddr,
    output logic [7:0]                  m_axi_awlen,
    output logic [2:0]                  m_axi_awsize,
    output logic [1:0]                  m_axi_awburst,
    output logic                        m_axi_awvalid,
    input  wire logic                   m_axi_awready,
    output logic [DATA_WIDTH-1:0]       m_axi_wdata,
    output logic [DATA_WIDTH/8-1:0]     m_axi_wstrb,
    output logic                        m_axi_wlast,
    output logic                        m_axi_wvalid,
    input  wire logic                   m_axi_wready,
    input  wire logic [1:0]             m_axi_bresp,
    input  wire logic                   m_axi_bvalid,
    output logic                        m_axi_bready
);
    localparam int unsigned ROW_BITS = 128;
    localparam int unsigned CAPACITY_BITS = $clog2(CAPACITY);
    localparam int unsigned FAN_BITS = $clog2(FAN_IN);
    // row counts and offsets, wide enough for a run length past any table
    localparam int unsigned COUNT_BITS = 40;

    if (CAPACITY < DATA_WIDTH / ROW_BITS) begin : g_capacity_check
        $error("CAPACITY must be at least a beat of rows, so a run starts on a beat");
    end

    typedef enum logic [2:0] {
        STATE_IDLE,
        STATE_FORM_RUNS,   // the first pass: table -> sorted runs in region A
        STATE_NEXT_PASS,   // done, or start the writer for a merge pass
        STATE_LOAD,        // point the cursors at the next FAN_IN runs
        STATE_MERGE,       // until the tree emits the group's last row
        STATE_END_PASS     // until the writer has every response
    } state_t;

    state_t state;

    logic [31:0]           rows;          // the table's
    logic [ADDR_WIDTH-1:0] source;        // where the pass reads its runs
    logic [ADDR_WIDTH-1:0] target;        // where it writes them
    logic [COUNT_BITS-1:0] run_rows;      // rows per run in the source
    logic [COUNT_BITS-1:0] runs;          // runs in the source
    logic [COUNT_BITS-1:0] next_run_row;  // the table row the next cursor's run starts at
    logic [FAN_BITS:0]     loading;       // the cursor being loaded
    logic                  last_group;    // the group merging ends the pass
    logic                  forming;       // the first pass is running

    // reader
    logic                  load_valid;
    logic [FAN_BITS-1:0]   load_cursor;
    logic [ADDR_WIDTH-1:0] load_address;
    logic [31:0]           load_rows;
    logic [FAN_IN-1:0]     cursor_idle;
    logic                  read_error;
    logic [FAN_IN-1:0]     cursor_valid;
    logic [FAN_IN-1:0]     cursor_ready;
    logic [FAN_IN*ROW_BITS-1:0] cursor_data;
    logic [FAN_IN-1:0]     cursor_last;

    // sorter (the first pass) and tree (the others)
    logic                  sorter_in_ready;
    logic                  sorter_out_valid;
    logic [ROW_BITS-1:0]   sorter_out_data;
    logic                  sorter_out_last;
    logic [FAN_IN-1:0]     tree_in_ready;
    logic                  tree_out_valid;
    logic [ROW_BITS-1:0]   tree_out_data;
    logic                  tree_out_last;

    // writer
    logic                  write_start;
    logic                  write_busy;
    logic                  write_done;
    logic                  write_error;
    logic                  out_valid;
    logic                  out_ready;
    logic [ROW_BITS-1:0]   out_data;
    logic                  out_last;

    // cursor 0 feeds the sorter in the first pass and the tree's input 0 after
    assign cursor_ready = forming ? {{(FAN_IN-1){1'b0}}, sorter_in_ready} : tree_in_ready;
    assign out_valid = forming ? sorter_out_valid : tree_out_valid;
    assign out_data = forming ? sorter_out_data : tree_out_data;
    // the pass's last row: the sorter's, or the last group's
    assign out_last = forming ? sorter_out_last : (tree_out_last && last_group);
    wire group_done = !forming && tree_out_valid && out_ready && tree_out_last;

    // the run the cursor being loaded reads: where it starts, and how many
    // of the table's rows are in it
    wire [COUNT_BITS-1:0] rows_wide = COUNT_BITS'(rows);
    wire run_exists = next_run_row < rows_wide;
    wire [COUNT_BITS-1:0] rows_after = rows_wide - next_run_row;
    assign load_valid = (state == STATE_LOAD) && (loading != (FAN_BITS+1)'(FAN_IN));
    assign load_cursor = loading[FAN_BITS-1:0];
    assign load_address = source + (ADDR_WIDTH'(next_run_row) << 4);
    assign load_rows = !run_exists ? 32'd0 : ((rows_after < run_rows) ? 32'(rows_after) : 32'(run_rows));

    always_ff @(posedge clk) begin
        if (rst) begin
            state <= STATE_IDLE;
            busy <= 1'b0;
            done <= 1'b0;
            error <= 1'b0;
            result_address <= '0;
            passes <= 8'd0;
            rows <= 32'd0;
            source <= '0;
            target <= '0;
            run_rows <= '0;
            runs <= '0;
            next_run_row <= '0;
            loading <= '0;
            last_group <= 1'b0;
            forming <= 1'b0;
            write_start <= 1'b0;
        end else begin
            write_start <= 1'b0;
            if (read_error || write_error) begin
                error <= 1'b1;
            end
            case (state)
                STATE_IDLE: begin
                    if (start) begin
                        busy <= 1'b1;
                        done <= 1'b0;
                        error <= 1'b0;
                        passes <= 8'd0;
                        rows <= row_count;
                        source <= table_address;
                        target <= region_a_address;
                        result_address <= region_a_address;
                        if (row_count == 32'd0) begin
                            // nothing to sort: an empty result in region A
                            busy <= 1'b0;
                            done <= 1'b1;
                        end else begin
                            // the table is one run for cursor 0 to stream
                            next_run_row <= '0;
                            loading <= '0;
                            forming <= 1'b1;
                            write_start <= 1'b1;
                            state <= STATE_FORM_RUNS;
                        end
                    end
                end
                STATE_FORM_RUNS: begin
                    // load cursor 0 once, then wait for the writer
                    if (loading == '0) begin
                        loading <= (FAN_BITS+1)'(1);
                    end else if (write_done && !write_start) begin
                        forming <= 1'b0;
                        passes <= 8'd1;
                        source <= region_a_address;
                        target <= region_b_address;
                        run_rows <= COUNT_BITS'(CAPACITY);
                        runs <= (rows_wide + COUNT_BITS'(CAPACITY - 1)) >> CAPACITY_BITS;
                        state <= STATE_NEXT_PASS;
                    end
                end
                STATE_NEXT_PASS: begin
                    if (runs == COUNT_BITS'(1)) begin
                        result_address <= source;
                        busy <= 1'b0;
                        done <= 1'b1;
                        state <= STATE_IDLE;
                    end else begin
                        next_run_row <= '0;
                        loading <= '0;
                        write_start <= 1'b1;
                        state <= STATE_LOAD;
                    end
                end
                STATE_LOAD: begin
                    if (loading != (FAN_BITS+1)'(FAN_IN)) begin
                        // one cursor a cycle; each is idle, its run delivered
                        loading <= loading + 1'b1;
                        next_run_row <= next_run_row + run_rows;
                    end else begin
                        // the group after this one would start past the table
                        last_group <= !run_exists;
                        state <= STATE_MERGE;
                    end
                end
                STATE_MERGE: begin
                    if (group_done) begin
                        loading <= '0;
                        state <= last_group ? STATE_END_PASS : STATE_LOAD;
                    end
                end
                STATE_END_PASS: begin
                    if (write_done && !write_start) begin
                        passes <= passes + 8'd1;
                        source <= target;
                        target <= source;
                        run_rows <= run_rows << FAN_BITS;
                        runs <= (runs + COUNT_BITS'(FAN_IN - 1)) >> FAN_BITS;
                        state <= STATE_NEXT_PASS;
                    end
                end
                default: state <= STATE_IDLE;
            endcase
        end
    end

    // in the first pass cursor 0 is loaded with the whole table
    wire first_load = (state == STATE_FORM_RUNS) && (loading == '0);

    dau_axi_run_reader #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .DATA_WIDTH(DATA_WIDTH),
        .CURSORS(FAN_IN)
    ) reader (
        .clk(clk),
        .rst(rst),
        .load_valid(load_valid || first_load),
        .load_cursor(first_load ? '0 : load_cursor),
        .load_address(first_load ? source : load_address),
        .load_rows(first_load ? rows : load_rows),
        .cursor_idle(cursor_idle),
        .error(read_error),
        .m_axi_araddr(m_axi_araddr),
        .m_axi_arlen(m_axi_arlen),
        .m_axi_arsize(m_axi_arsize),
        .m_axi_arburst(m_axi_arburst),
        .m_axi_arvalid(m_axi_arvalid),
        .m_axi_arready(m_axi_arready),
        .m_axi_rdata(m_axi_rdata),
        .m_axi_rresp(m_axi_rresp),
        .m_axi_rlast(m_axi_rlast),
        .m_axi_rvalid(m_axi_rvalid),
        .m_axi_rready(m_axi_rready),
        .row_valid(cursor_valid),
        .row_ready(cursor_ready),
        .row_data(cursor_data),
        .row_last(cursor_last)
    );

    logic        sorter_status_valid;
    logic        sorter_status_error;
    logic [7:0]  sorter_status_error_code;
    logic [63:0] sorter_count;

    dau_streaming_merge_sorter #(
        .CAPACITY(CAPACITY),
        .SLOTS(1),
        .KEY_WIDTH(KEY_WIDTH)
    ) sorter (
        .clk(clk),
        .rst(rst),
        .input_valid(forming && cursor_valid[0]),
        .input_ready(sorter_in_ready),
        .input_data(cursor_data[ROW_BITS-1:0]),
        .input_last(cursor_last[0]),
        .output_valid(sorter_out_valid),
        .output_ready(forming && out_ready),
        .output_data(sorter_out_data),
        .output_last(sorter_out_last),
        .status_valid(sorter_status_valid),
        .status_ready(1'b1),
        .status_error(sorter_status_error),
        .status_error_code(sorter_status_error_code),
        .sorted_count(sorter_count)
    );

    dau_run_merge_tree #(
        .FAN_IN(FAN_IN),
        .KEY_WIDTH(KEY_WIDTH)
    ) tree (
        .clk(clk),
        .rst(rst),
        .input_valid(forming ? '0 : cursor_valid),
        .input_ready(tree_in_ready),
        .input_data(cursor_data),
        .input_last(cursor_last),
        .output_valid(tree_out_valid),
        .output_ready(!forming && out_ready),
        .output_data(tree_out_data),
        .output_last(tree_out_last)
    );

    logic [31:0] rows_written;

    dau_axi_row_writer #(
        .ADDR_WIDTH(ADDR_WIDTH),
        .DATA_WIDTH(DATA_WIDTH)
    ) writer (
        .clk(clk),
        .rst(rst),
        .start(write_start),
        .write_address(target),
        .busy(write_busy),
        .done(write_done),
        .error(write_error),
        .rows_written(rows_written),
        .row_valid(out_valid),
        .row_ready(out_ready),
        .row_data(out_data),
        .row_last(out_last),
        .m_axi_awaddr(m_axi_awaddr),
        .m_axi_awlen(m_axi_awlen),
        .m_axi_awsize(m_axi_awsize),
        .m_axi_awburst(m_axi_awburst),
        .m_axi_awvalid(m_axi_awvalid),
        .m_axi_awready(m_axi_awready),
        .m_axi_wdata(m_axi_wdata),
        .m_axi_wstrb(m_axi_wstrb),
        .m_axi_wlast(m_axi_wlast),
        .m_axi_wvalid(m_axi_wvalid),
        .m_axi_wready(m_axi_wready),
        .m_axi_bresp(m_axi_bresp),
        .m_axi_bvalid(m_axi_bvalid),
        .m_axi_bready(m_axi_bready)
    );

    wire unused = &{1'b0, cursor_idle, write_busy, rows_written, sorter_status_valid, sorter_status_error, sorter_status_error_code, sorter_count};
endmodule

`default_nettype wire
