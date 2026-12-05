`default_nettype none

// Composed simulation top: dau_sort_engine against dau_axi_ram_sim. The
// bench loads a table into the RAM through the backdoor, starts a sort with
// the table's and the two regions' addresses, and reads the sorted rows back
// from the region the engine names. One backdoor word is one beat.
module dau_sort_engine_sim #(
    parameter int unsigned MEM_WORDS = 16384,
    parameter int unsigned DATA_WIDTH = 512,
    parameter int unsigned CAPACITY = 8,
    parameter int unsigned FAN_IN = 4,
    parameter int unsigned READ_LATENCY = 4
) (
    input  wire logic                  clk,
    input  wire logic                  rst,

    input  wire logic                  start,
    input  wire logic [31:0]           table_address,
    input  wire logic [31:0]           row_count,
    input  wire logic [31:0]           region_a_address,
    input  wire logic [31:0]           region_b_address,
    output logic                       busy,
    output logic                       done,
    output logic                       error,
    output logic [31:0]                result_address,
    output logic [7:0]                 passes,

    input  wire logic                  bd_write,
    input  wire logic [31:0]           bd_index,
    input  wire logic [DATA_WIDTH-1:0] bd_wdata,
    output logic [DATA_WIDTH-1:0]      bd_rdata
);
    logic [31:0]             m_axi_araddr;
    logic [7:0]              m_axi_arlen;
    logic [2:0]              m_axi_arsize;
    logic [1:0]              m_axi_arburst;
    logic                    m_axi_arvalid;
    logic                    m_axi_arready;
    logic [DATA_WIDTH-1:0]   m_axi_rdata;
    logic [1:0]              m_axi_rresp;
    logic                    m_axi_rlast;
    logic                    m_axi_rvalid;
    logic                    m_axi_rready;
    logic [31:0]             m_axi_awaddr;
    logic [7:0]              m_axi_awlen;
    logic [2:0]              m_axi_awsize;
    logic [1:0]              m_axi_awburst;
    logic                    m_axi_awvalid;
    logic                    m_axi_awready;
    logic [DATA_WIDTH-1:0]   m_axi_wdata;
    logic [DATA_WIDTH/8-1:0] m_axi_wstrb;
    logic                    m_axi_wlast;
    logic                    m_axi_wvalid;
    logic                    m_axi_wready;
    logic [1:0]              m_axi_bresp;
    logic                    m_axi_bvalid;
    logic                    m_axi_bready;

    dau_sort_engine #(
        .ADDR_WIDTH(32),
        .DATA_WIDTH(DATA_WIDTH),
        .CAPACITY(CAPACITY),
        .FAN_IN(FAN_IN)
    ) engine (
        .clk(clk),
        .rst(rst),
        .start(start),
        .table_address(table_address),
        .row_count(row_count),
        .region_a_address(region_a_address),
        .region_b_address(region_b_address),
        .busy(busy),
        .done(done),
        .error(error),
        .result_address(result_address),
        .passes(passes),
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

    dau_axi_ram_sim #(
        .ADDR_WIDTH(32),
        .MEM_WORDS(MEM_WORDS),
        .READ_LATENCY(READ_LATENCY),
        .DATA_WIDTH(DATA_WIDTH)
    ) ram (
        .clk(clk),
        .rst(rst),
        .s_axi_araddr(m_axi_araddr),
        .s_axi_arlen(m_axi_arlen),
        .s_axi_arsize(m_axi_arsize),
        .s_axi_arburst(m_axi_arburst),
        .s_axi_arvalid(m_axi_arvalid),
        .s_axi_arready(m_axi_arready),
        .s_axi_rdata(m_axi_rdata),
        .s_axi_rresp(m_axi_rresp),
        .s_axi_rlast(m_axi_rlast),
        .s_axi_rvalid(m_axi_rvalid),
        .s_axi_rready(m_axi_rready),
        .s_axi_awaddr(m_axi_awaddr),
        .s_axi_awlen(m_axi_awlen),
        .s_axi_awsize(m_axi_awsize),
        .s_axi_awburst(m_axi_awburst),
        .s_axi_awvalid(m_axi_awvalid),
        .s_axi_awready(m_axi_awready),
        .s_axi_wdata(m_axi_wdata),
        .s_axi_wstrb(m_axi_wstrb),
        .s_axi_wlast(m_axi_wlast),
        .s_axi_wvalid(m_axi_wvalid),
        .s_axi_wready(m_axi_wready),
        .s_axi_bresp(m_axi_bresp),
        .s_axi_bvalid(m_axi_bvalid),
        .s_axi_bready(m_axi_bready),
        .bd_write(bd_write),
        .bd_index(bd_index),
        .bd_wdata(bd_wdata),
        .bd_rdata(bd_rdata)
    );
endmodule

`default_nettype wire
