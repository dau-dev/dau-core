"""A group table can present status and the final count together."""

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import RisingEdge


@cocotb.test()
async def final_count_waits_for_the_previous_burst(dut):
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start())
    dut.rst.value = 1
    dut.start.value = 0
    dut.output_address.value = 0
    dut.m_axi_awready.value = 1
    dut.m_axi_wready.value = 1
    dut.m_axi_bvalid.value = 0
    dut.m_axi_bresp.value = 0
    dut.record_valid.value = 0
    dut.status_valid.value = 0
    dut.status_error.value = 0
    dut.status_error_code.value = 0
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    dut.start.value = 1
    await RisingEdge(dut.clk)
    dut.start.value = 0

    # 43 three-word groups: the last count starts a new burst.
    words = [word for key in range(43) for word in (key, key * 2, 2)]
    sent = 0
    received = []
    status_sent = False
    for _ in range(1000):
        last = sent == len(words) - 1
        dut.record_valid.value = int(sent < len(words))
        dut.record_last.value = int(last)
        if sent < len(words):
            dut.record_data.value = words[sent]
        dut.status_valid.value = int(sent >= len(words) - 1 and not status_sent)
        await RisingEdge(dut.clk)
        if dut.record_valid.value and dut.record_ready.value:
            sent += 1
        if dut.status_valid.value and dut.status_ready.value:
            status_sent = True
        if dut.m_axi_wvalid.value:
            received.append(int(dut.m_axi_wdata.value))
        dut.m_axi_bvalid.value = int(dut.m_axi_wvalid.value and dut.m_axi_wlast.value)
        if dut.done.value:
            assert not dut.error.value
            assert int(dut.result_length_bytes.value) == len(words) * 8
            assert received == words
            assert status_sent
            return
    raise AssertionError("record writer did not finish")
