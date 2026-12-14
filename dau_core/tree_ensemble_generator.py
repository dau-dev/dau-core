"""Renders the tree-ensemble core: one row per cycle, every tree walked in parallel.

A row is one beat: its own quad row in slot 0, and ``features`` unsigned
``feature_bits`` fields from 32-bit field ``feature_field`` on (field 2 puts
them behind the row's key and value). The core hands on slot 0 with the
margin (the exact sum of the leaves the row reaches, see
:mod:`dau_core.tree_ensemble`) written into one of its four fields and every
other slot set to the all-ones pad, so the wide cores behind it see one quad
row a beat. A row whose margin is below the threshold becomes a whole pad
beat, the wide lane's drop; the smallest threshold keeps every row. A
calibrated probability threshold is one integer compare on the margin
because calibration is monotone.

Two variants, chosen by ``memory_backed``:

- memory-backed: every tree level keeps ``(feature, threshold)`` per node in a
  small memory addressed by the node index and every tree its leaves, all
  written by a LOAD batch (``cfg_load``), so a retrained model of the same
  shape or smaller is a reload, not a rebuild. The margin threshold is the
  image's first entry, so a new probability bound is a reload too. A level
  costs three stages: read the node, select the feature, compare.
- baked: the model's features, thresholds and leaves are constants in the
  rendered source, so the comparisons are against constants and a level is
  one stage. A new model is a new render and a rebuild; the margin threshold
  is the ``cfg_threshold`` port.

Why generated: the baked variant's constants are the model, and the memory
variant shares its pipeline, adder tree and output path. The pipeline runs
free (no stall enable across thousands of registers); an output FIFO absorbs
backpressure and ``input_ready`` follows the rows in flight, so every row the
core accepts has a FIFO slot when it leaves the pipeline.
"""

# NOTE: no `from __future__ import annotations` -- ccflow's Flow.call
# inspects the real annotation objects on __call__

from ccflow import Flow

from .generators import CoreGenerator, RenderContext, RenderedCore
from .tree_ensemble import TreeEnsembleModel, TreeEnsembleShape

__all__ = ("TreeEnsembleCoreGenerator",)


def _bits(count: int) -> int:
    """Bits to index ``count`` values (at least one)."""
    return max(1, (count - 1).bit_length())


def _array(values, width: int) -> str:
    """A SystemVerilog unpacked-array literal of unsigned ``width``-bit values;
    nested sequences nest."""
    if isinstance(values, int):
        return f"{width}'h{values & ((1 << width) - 1):x}"
    return "'{" + ", ".join(_array(v, width) for v in values) + "}"


class TreeEnsembleCoreGenerator(CoreGenerator):
    """Renders ``module`` for one shape, memory-backed or baked.

    A baked core renders ``model``, or the random model ``seed`` names when
    there is none (the registry's characterization points).
    """

    module: str = "dau_tree_ensemble"
    shape: TreeEnsembleShape = TreeEnsembleShape()
    memory_backed: bool = True
    slots: int = 4
    feature_field: int = 0
    seed: int = 0
    model: TreeEnsembleModel | None = None

    def model_post_init(self, context) -> None:
        super().model_post_init(context)
        if self.slots not in (1, 2, 4, 8):
            raise ValueError("slots must be 1, 2, 4 or 8")
        if self.feature_field < 0 or 32 * self.feature_field + self.shape.features * self.shape.feature_bits > self.slots * 128:
            raise ValueError(
                f"{self.shape.features} features of {self.shape.feature_bits} bits from field {self.feature_field} do not fit a {self.slots * 128}-bit beat"
            )
        if self.model is not None and (self.memory_backed or self.model.shape != self.shape):
            raise ValueError("a model is rendered only into a baked core of its own shape")

    @property
    def source_name(self) -> str:
        return f"{self.module}.sv"

    @property
    def level_stages(self) -> int:
        return 3 if self.memory_backed else 1

    @property
    def sum_levels(self) -> tuple[int, ...]:
        """Operand counts down the adder tree, the leaves first."""
        counts = [self.shape.trees]
        while counts[-1] > 1:
            counts.append((counts[-1] + 1) // 2)
        return tuple(counts)

    @property
    def latency(self) -> int:
        """The stage at which a row's margin is complete; the row reaches the
        output FIFO the cycle after."""
        return self.shape.depth * self.level_stages + len(self.sum_levels)

    def baked_model(self) -> TreeEnsembleModel:
        return self.model if self.model is not None else TreeEnsembleModel.random(self.shape, self.seed)

    @Flow.call
    def __call__(self, context: RenderContext) -> RenderedCore:  # noqa: ARG002 (ccflow interface)
        s = self.shape
        width = self.slots * 128
        fid_bits = _bits(s.features)
        fifo_depth = 1 << (self.latency + 4 - 1).bit_length()
        params = {
            "TREES": s.trees,
            "DEPTH": s.depth,
            "FEATURES": s.features,
            "FEATURE_BITS": s.feature_bits,
            "LEAF_BITS": s.leaf_bits,
            "SLOTS": self.slots,
            "FEATURE_FIELD": self.feature_field,
            "MEMORY_BACKED": int(self.memory_backed),
        }
        features_line = f"    localparam int FEATURES = {s.features};\n" if self.memory_backed else ""
        levels = "\n".join(self._memory_level(level) if self.memory_backed else self._baked_level(level) for level in range(s.depth))
        leaf_stage = self._memory_leaves() if self.memory_backed else self._baked_leaves()
        load_port = "    input  wire logic                cfg_load,       // 1 = this batch is a LOAD image, 0 = rows\n" if self.memory_backed else ""
        threshold_port = "" if self.memory_backed else "    input  wire logic [31:0]         cfg_threshold,  // signed margin threshold\n"
        threshold_reg = "" if self.memory_backed else "    logic signed [31:0] threshold;\n"
        threshold_latch = "" if self.memory_backed else "\n                    threshold <= cfg_threshold;"
        threshold_source = "the LOAD image's first entry" if self.memory_backed else "cfg_threshold"
        variant = (
            "MEMORY-BACKED: nodes, leaves and the margin threshold are written by a LOAD batch,\n// so a new model of this shape or smaller, or a new threshold, is a reload."
            if self.memory_backed
            else f"BAKED: the model (seed {self.seed} unless one was given) is constants below;\n// a new model is a rebuild."
        )
        text = f"""`default_nettype none

// GENERATED by dau_core.tree_ensemble_generator.TreeEnsembleCoreGenerator -- do not edit.
//
// Tree ensemble over one {width}-bit row a beat: {s.trees} full trees of depth {s.depth} over
// {s.features} unsigned {s.feature_bits}-bit features at bits [{32 * self.feature_field} + {s.feature_bits}*f +: {s.feature_bits}], {s.leaf_bits}-bit signed leaves.
// {variant}
//
// A row walks every tree at once: node n goes to 2n+1 when its feature is below
// its threshold, else 2n+2, and the leaves reached sum exactly to the margin
// (dau_core.tree_ensemble). The core hands on slot 0, the row's quad row, with
// the margin written, sign-extended, into its field cfg_dst_field, and every
// other slot PAD, so a wide core behind it sees one row a beat; a row whose
// margin is below the signed threshold ({threshold_source}) becomes a whole
// PAD beat instead, and the smallest threshold keeps every row. A PAD beat
// passes unscored. Config latches on the first beat of a batch, and a batch is
// accepted only once the one before it has left, so rows never see a load or
// another batch's config. Silent on success.
//
// The pipeline runs free; a row's margin is complete at stage {self.latency} and the row
// enters a {fifo_depth}-deep output FIFO. input_ready counts the rows in flight against
// the FIFO, so backpressure never stalls the pipeline and never drops a row.
module {self.module} #(
    parameter int SLOTS = {self.slots}  // the beat this core was rendered for; a wide lane passes its own
) (
    input  wire logic                clk,
    input  wire logic                rst,
{load_port}    input  wire logic [1:0]          cfg_dst_field,  // field of slot 0 the margin is written to
{threshold_port}    input  wire logic                input_valid,
    output logic                     input_ready,
    input  wire logic [{width - 1}:0]      input_data,
    input  wire logic                input_last,
    output logic                     output_valid,
    input  wire logic                output_ready,
    output logic [{width - 1}:0]           output_data,
    output logic                     output_last,
    output logic                     status_valid,
    input  wire logic                status_ready,
    output logic                     status_error,
    output logic [7:0]               status_error_code
);
    localparam int TREES = {s.trees};
{features_line}    localparam int FB = {s.feature_bits};      // feature and threshold bits
    localparam int LB = {s.leaf_bits};      // leaf bits
    localparam int FID = {fid_bits};      // feature-select bits
    localparam int W = {width};
    localparam int FOFF = {32 * self.feature_field};      // bit of the first feature
    localparam int M = {self.latency};       // stage at which the margin is complete
    localparam int FIFO_DEPTH = {fifo_depth};
    localparam int FA = {_bits(fifo_depth)};
    localparam logic [W-1:0] PAD = {{W{{1'b1}}}};

    if (SLOTS != {self.slots}) begin : g_rendered_slots
        $error("{self.module} is rendered for {self.slots} slots a beat");
    end

    logic input_fire;
    logic output_fire;
    logic first_beat;
    logic accepted_beat;
    logic batch_open;
    logic batch_input_closed;
    logic [1:0] active_dst;
{threshold_reg}    logic [FA:0] in_flight;

    // the row and its flags, one register per stage: the pipeline never stalls
    logic         valid_p [0:M];
    logic         last_p  [0:M];
    logic         pad_p   [0:M];
    /* verilator lint_off UNUSEDSIGNAL */
    logic [W-1:0] rec_p   [0:M];
    /* verilator lint_on UNUSEDSIGNAL */

    assign input_fire = input_valid && input_ready;
    assign output_fire = output_valid && output_ready;
    assign first_beat = !batch_open;

    always_ff @(posedge clk) begin
        rec_p[0] <= input_data;
        last_p[0] <= input_last;
        pad_p[0] <= (input_data == PAD);
        for (int k = 1; k <= M; k++) begin
            rec_p[k] <= rec_p[k-1];
            last_p[k] <= last_p[k-1];
            pad_p[k] <= pad_p[k-1];
        end
    end

{self._load(s) if self.memory_backed else self._no_load()}
{levels}
{leaf_stage}
{self._adder_tree()}
    // stage M: slot 0 with the margin in its field, the other slots PAD; or
    // the whole beat PAD for a dropped row
    logic [W-1:0] composed;
    logic keep;
    assign keep = margin >= threshold;
    always_comb begin
        composed = PAD;
        if (!pad_p[M] && keep) begin
            composed[127:0] = rec_p[M][127:0];
            composed[32*active_dst +: 32] = margin;
        end
    end

    // the output FIFO and its registered head
    logic [W:0]  fifo [0:FIFO_DEPTH-1];
    logic [FA:0] wr_ptr;
    logic [FA:0] rd_ptr;
    logic        fifo_empty;
    assign fifo_empty = (wr_ptr == rd_ptr);

    always_ff @(posedge clk) begin
        if (valid_p[M]) fifo[wr_ptr[FA-1:0]] <= {{last_p[M], composed}};
        if ((!output_valid || output_ready) && !fifo_empty) {{output_last, output_data}} <= fifo[rd_ptr[FA-1:0]];
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            wr_ptr <= '0;
            rd_ptr <= '0;
            output_valid <= 1'b0;
            in_flight <= '0;
            batch_open <= 1'b0;
            batch_input_closed <= 1'b0;
            for (int k = 0; k <= M; k++) valid_p[k] <= 1'b0;
        end else begin
            valid_p[0] <= accepted_beat;
            for (int k = 1; k <= M; k++) valid_p[k] <= valid_p[k-1];
            if (valid_p[M]) wr_ptr <= wr_ptr + 1'b1;
            if ((!output_valid || output_ready) && !fifo_empty) begin
                rd_ptr <= rd_ptr + 1'b1;
                output_valid <= 1'b1;
            end else if (output_ready) begin
                output_valid <= 1'b0;
            end
            case ({{accepted_beat, output_fire}})
                2'b10: in_flight <= in_flight + 1'b1;
                2'b01: in_flight <= in_flight - 1'b1;
                default: ;
            endcase
            if (output_fire && output_last) begin
                batch_open <= 1'b0;
                batch_input_closed <= 1'b0;
            end
            if (accepted_beat) begin
                if (first_beat) begin
                    batch_open <= 1'b1;
                    active_dst <= cfg_dst_field;{threshold_latch}
                end
                if (input_last) batch_input_closed <= 1'b1;
            end
        end
    end
endmodule

`default_nettype wire
"""
        return RenderedCore(module=self.module, source_name=self.source_name, text=text, parameters=params)

    def _no_load(self) -> str:
        return """    // no LOAD path: the model is constants, so status never raises
    assign input_ready = !batch_input_closed && (in_flight < (FA+1)'(FIFO_DEPTH));
    assign accepted_beat = input_fire;
    assign status_valid = 1'b0;
    assign status_error = 1'b0;
    assign status_error_code = 8'd0;
    /* verilator lint_off UNUSEDSIGNAL */
    logic unused_status_ready;
    assign unused_status_ready = status_ready;
    /* verilator lint_on UNUSEDSIGNAL */
"""

    def _load(self, s: TreeEnsembleShape) -> str:
        entries = self.slots * 4
        return f"""    // The LOAD batch: {s.image_entries} 32-bit entries, {entries} a beat (entry i of a beat at
    // [32*i +: 32]), written one a cycle. First the signed margin threshold,
    // then per tree its nodes breadth first as feature << 16 | threshold, then
    // its leaves; the last beat is padded with entries that are ignored. Any
    // other number of beats reports ERR_LOAD.
    localparam int BEAT_ENTRIES = {entries};
    localparam int IW = {_bits(entries)};
    localparam int TB = {_bits(s.trees)};
    localparam int LVB = {s.depth.bit_length()};
    localparam int DEPTH = {s.depth};
    localparam logic [7:0] ERR_LOAD = 8'd3;

    typedef enum logic [2:0] {{
        S_PROBE,       // idle, or scoring rows
        S_LOAD_WRITE,  // writing the held image beat, one entry a cycle
        S_LOAD_ACCEPT, // waiting for the next image beat
        S_DRAIN_LOAD,  // over-long image: consume to input_last, then ERR_LOAD
        S_STATUS       // hold a close-out until accepted
    }} state_t;

    state_t state;
    /* verilator lint_off UNUSEDSIGNAL */
    logic [W-1:0]      load_beat;
    logic [31:0]       load_entry;
    /* verilator lint_on UNUSEDSIGNAL */
    logic              load_beat_last;
    logic [IW-1:0]     load_index;
    logic [TB-1:0]     ld_tree;
    logic [LVB-1:0]    ld_level;   // DEPTH = the leaves
    logic [DEPTH-1:0]  ld_offset;
    logic              ld_done;
    logic              ld_head;    // the next entry is the margin threshold
    logic signed [31:0] threshold; // rows whose margin is below it become PAD
    logic              load_we;
    logic              ld_level_end;
    logic              ld_final;
    logic [FID+FB-1:0] load_node;
    logic [LB-1:0]     load_leaf;

    always_comb begin
        unique case (state)
            S_PROBE:                     input_ready = !batch_input_closed && (in_flight < (FA+1)'(FIFO_DEPTH));
            S_LOAD_ACCEPT, S_DRAIN_LOAD: input_ready = 1'b1;
            default:                     input_ready = 1'b0;
        endcase
    end

    assign accepted_beat = input_fire && (state == S_PROBE) && !(first_beat && cfg_load);
    assign load_we = (state == S_LOAD_WRITE) && !ld_done && !ld_head;
    assign load_entry = load_beat[32*load_index +: 32];
    assign load_node = {{load_entry[16 +: FID], load_entry[FB-1:0]}};
    assign load_leaf = load_entry[LB-1:0];
    // level l holds 2**l entries and the leaves 2**DEPTH
    assign ld_level_end = (ld_offset == DEPTH'((1 << ld_level) - 1));
    assign ld_final = ld_level_end && (ld_level == LVB'(DEPTH)) && (ld_tree == TB'(TREES - 1));

    // written by a LOAD only, which starts with no row in flight
    always_ff @(posedge clk) begin
        if (state == S_LOAD_WRITE && ld_head) threshold <= load_entry;
    end

    always_ff @(posedge clk) begin
        if (rst) begin
            state <= S_PROBE;
            load_beat_last <= 1'b0;
            load_index <= '0;
            ld_tree <= '0;
            ld_level <= '0;
            ld_offset <= '0;
            ld_done <= 1'b0;
            ld_head <= 1'b0;
            status_valid <= 1'b0;
            status_error <= 1'b0;
            status_error_code <= 8'd0;
        end else begin
            case (state)
                S_PROBE: begin
                    if (input_fire && first_beat && cfg_load) begin
                        load_beat <= input_data;
                        load_beat_last <= input_last;
                        load_index <= '0;
                        ld_tree <= '0;
                        ld_level <= '0;
                        ld_offset <= '0;
                        ld_done <= 1'b0;
                        ld_head <= 1'b1;
                        state <= S_LOAD_WRITE;
                    end
                end
                S_LOAD_WRITE: begin
                    load_index <= load_index + 1'b1;
                    ld_head <= 1'b0;
                    if (load_we) begin
                        if (ld_final) begin
                            ld_done <= 1'b1;
                        end else if (ld_level_end) begin
                            ld_offset <= '0;
                            if (ld_level == LVB'(DEPTH)) begin
                                ld_level <= '0;
                                ld_tree <= ld_tree + 1'b1;
                            end else begin
                                ld_level <= ld_level + 1'b1;
                            end
                        end else begin
                            ld_offset <= ld_offset + 1'b1;
                        end
                    end
                    if (load_index == IW'(BEAT_ENTRIES - 1)) begin
                        // exact when the image ends in this beat and this beat is the last
                        if (load_beat_last) raise(!(ld_done || (load_we && ld_final)));
                        else if (ld_done || (load_we && ld_final)) state <= S_DRAIN_LOAD;
                        else state <= S_LOAD_ACCEPT;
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
                S_DRAIN_LOAD: begin
                    if (input_fire && input_last) raise(1'b1);
                end
                S_STATUS: begin
                    if (status_ready) begin
                        status_valid <= 1'b0;
                        status_error <= 1'b0;
                        status_error_code <= 8'd0;
                        state <= S_PROBE;
                    end
                end
                default: state <= S_PROBE;
            endcase
        end
    end

    task automatic raise(input logic error);
        begin
            status_valid <= 1'b1;
            status_error <= error;
            status_error_code <= error ? ERR_LOAD : 8'd0;
            state <= S_STATUS;
        end
    endtask
"""

    def _memory_level(self, level: int) -> str:
        a, b = 1 + 3 * level, 2 + 3 * level
        entries = 1 << level
        index = f"logic [{level - 1}:0] idx_a_{level} [TREES];\n    logic [{level - 1}:0] idx_b_{level} [TREES];\n    " if level else ""
        write_addr = f"ld_offset[{level - 1}:0]" if level else "0"
        read_addr = f"path_{level}[t]" if level else "0"
        carry = f"\n            idx_a_{level}[t] <= path_{level}[t];\n            idx_b_{level}[t] <= idx_a_{level}[t];" if level else ""
        step = f"{{idx_b_{level}[t], !(sel_{level}[t] < thr_b_{level}[t])}}" if level else f"!(sel_{level}[t] < thr_b_{level}[t])"
        return f"""    // level {level}: read the node (stage {a}), select its feature (stage {b}), compare (stage {b + 1})
    logic [FID+FB-1:0] node_{level} [TREES];
    logic [FID-1:0] fid_{level} [TREES];
    logic [FB-1:0] thr_a_{level} [TREES];
    logic [FB-1:0] thr_b_{level} [TREES];
    logic [FB-1:0] sel_{level} [TREES];
    {index}logic [{level}:0] path_{level + 1} [TREES];
    logic [FB-1:0] feat_{level} [0:(1<<FID)-1];
    always_comb begin
        for (int f = 0; f < (1 << FID); f++) feat_{level}[f] = '0;
        for (int f = 0; f < FEATURES; f++) feat_{level}[f] = rec_p[{a}][FOFF + FB*f +: FB];
    end
    for (genvar t = 0; t < TREES; t++) begin : g_node_{level}
        logic [FID+FB-1:0] mem [0:{entries - 1}];
        initial for (int i = 0; i < {entries}; i++) mem[i] = '0;
        always_ff @(posedge clk) begin
            if (load_we && ld_tree == TB'(t) && ld_level == LVB'({level})) mem[{write_addr}] <= load_node;
        end
        assign node_{level}[t] = mem[{read_addr}];
    end
    always_ff @(posedge clk) begin
        for (int t = 0; t < TREES; t++) begin
            fid_{level}[t] <= node_{level}[t][FB +: FID];
            thr_a_{level}[t] <= node_{level}[t][FB-1:0];
            sel_{level}[t] <= feat_{level}[fid_{level}[t]];
            thr_b_{level}[t] <= thr_a_{level}[t];{carry}
            path_{level + 1}[t] <= {step};
        end
    end
"""

    def _baked_level(self, level: int) -> str:
        model = self.baked_model()
        first = (1 << level) - 1
        nodes = range(first, first + (1 << level))
        fids = [[model.feature[t][n] for n in nodes] for t in range(self.shape.trees)]
        thresholds = [[model.threshold[t][n] for n in nodes] for t in range(self.shape.trees)]
        step = f"{{path_{level}[t], !cmp_{level}[t][path_{level}[t]]}}" if level else f"!cmp_{level}[t][0]"
        return f"""    // level {level} (stage {level + 1}): every node of the level compares against its constant,
    // and the node index picks one
    localparam logic [FID-1:0] FID_{level} [TREES][{1 << level}] = {_array(fids, _bits(self.shape.features))};
    localparam logic [FB-1:0] THR_{level} [TREES][{1 << level}] = {_array(thresholds, self.shape.feature_bits)};
    logic [{(1 << level) - 1}:0] cmp_{level} [TREES];
    logic [{level}:0] path_{level + 1} [TREES];
    always_comb begin
        for (int t = 0; t < TREES; t++) begin
            for (int n = 0; n < {1 << level}; n++) cmp_{level}[t][n] = rec_p[{level}][FOFF + FB*FID_{level}[t][n] +: FB] < THR_{level}[t][n];
        end
    end
    always_ff @(posedge clk) begin
        for (int t = 0; t < TREES; t++) path_{level + 1}[t] <= {step};
    end
"""

    def _memory_leaves(self) -> str:
        depth = self.shape.depth
        return f"""    // the leaves (stage {depth * 3 + 1})
    logic signed [LB-1:0] leaf_value [TREES];
    logic signed [LB-1:0] sum_0 [TREES];
    for (genvar t = 0; t < TREES; t++) begin : g_leaf
        logic [LB-1:0] mem [0:{(1 << depth) - 1}];
        initial for (int i = 0; i < {1 << depth}; i++) mem[i] = '0;
        always_ff @(posedge clk) begin
            if (load_we && ld_tree == TB'(t) && ld_level == LVB'(DEPTH)) mem[ld_offset] <= load_leaf;
        end
        assign leaf_value[t] = mem[path_{depth}[t]];
    end
    always_ff @(posedge clk) begin
        for (int t = 0; t < TREES; t++) sum_0[t] <= leaf_value[t];
    end
"""

    def _baked_leaves(self) -> str:
        depth = self.shape.depth
        model = self.baked_model()
        return f"""    // the leaves (stage {depth + 1})
    localparam logic [LB-1:0] LEAF [TREES][{1 << depth}] = {_array(model.leaf, self.shape.leaf_bits)};
    logic signed [LB-1:0] sum_0 [TREES];
    always_ff @(posedge clk) begin
        for (int t = 0; t < TREES; t++) sum_0[t] <= LEAF[t][path_{depth}[t]];
    end
"""

    def _adder_tree(self) -> str:
        counts = self.sum_levels
        lines = ["    // the adder tree, one level a stage, each level a bit wider"]
        for k in range(1, len(counts)):
            n, previous = counts[k], counts[k - 1]
            lines.append(f"    logic signed [LB+{k - 1}:0] sum_{k} [{n}];")
            lines.append("    always_ff @(posedge clk) begin")
            for i in range(n):
                if 2 * i + 1 < previous:
                    lines.append(f"        sum_{k}[{i}] <= sum_{k - 1}[{2 * i}] + sum_{k - 1}[{2 * i + 1}];")
                else:
                    lines.append(f"        sum_{k}[{i}] <= (LB+{k})'(sum_{k - 1}[{2 * i}]);")
            lines.append("    end")
        lines.append("    logic signed [31:0] margin;")
        lines.append(f"    assign margin = 32'(sum_{len(counts) - 1}[0]);")
        return "\n".join(lines) + "\n"
