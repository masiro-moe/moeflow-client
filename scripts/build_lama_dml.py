"""R32: build a DirectML-safe variant of LaMa-Manga fp16 ONNX.

Root cause: FFC FFT decomposition contains MatMul with a rank-5 B operand
(e.g. ``/model/model.5/conv1/ffc/convg2g/fu/rttn/MatMul_5``). The DirectML EP in
onnxruntime-directml 1.24.4 only supports MatMul up to rank 4 and raises
E_INVALIDARG (0x80070057) with a GBK error message, which the Python binding
mis-decodes as UnicodeDecodeError. This pass flattens the leading batch dims of
such MatMul nodes into a single batch dim (rank-3 B / rank-4 result max), then
reshapes the output back, which is mathematically identical.

Usage (from repository root):
    pip install onnx                      # required
    .\.venv\Scripts\python.exe scripts\build_lama_dml.py
    # optional CPU-equivalence check also needs onnxruntime:
    .\.venv\Scripts\python.exe scripts\build_lama_dml.py --verify
"""
from __future__ import annotations

import argparse
import hashlib
import os
import sys
from pathlib import Path

import numpy as np
import onnx
from onnx import helper, numpy_helper, shape_inference

_REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SRC = str(_REPO_ROOT / "models" / "lama-manga" / "lama-manga_fp16.onnx")
DEFAULT_DST = str(_REPO_ROOT / "models" / "lama-manga" / "lama-manga_fp16_dml.onnx")


def _rank(value_info) -> int | None:
    if value_info is None:
        return None
    tt = value_info.type.tensor_type
    if tt.HasField("shape"):
        return len(tt.shape.dim)
    return None


def transform(model: onnx.ModelProto) -> tuple[onnx.ModelProto, list[dict]]:
    # Infer shapes to know the static ranks. Data propagation helps through
    # shape ops, but ranks are already available from the model's value_info
    # for the MatMul outputs; fall back to consumer/producer-based inference.
    inferred = shape_inference.infer_shapes(model, strict_mode=False, data_prop=True)
    vi = {}
    for coll in (inferred.graph.input, inferred.graph.value_info, inferred.graph.output):
        for v in coll:
            vi[v.name] = v
    ranks = {name: _rank(v) for name, v in vi.items()}

    nodes = list(inferred.graph.node)
    initializers = list(inferred.graph.initializer)
    transformed: list[dict] = []
    out_nodes = []
    counter = 0

    for node in nodes:
        if node.op_type != "MatMul" or len(node.input) != 2:
            out_nodes.append(node)
            continue
        a_name, b_name = node.input
        a_rank = ranks.get(a_name)
        b_rank = ranks.get(b_name)
        # Also try the producer's output shape (same as value_info).
        if (a_rank is None or b_rank is None) and node.output and node.output[0] in ranks:
            pass
        if b_rank is None or b_rank <= 4 or (a_rank is not None and a_rank > 2):
            out_nodes.append(node)
            continue
        counter += 1
        prefix = f"r32_dml_mm{counter}"
        out_name = node.output[0]
        r = b_rank
        # constants
        minus1 = f"{prefix}_minus1"
        starts_prefix = f"{prefix}_starts_prefix"
        ends_prefix = f"{prefix}_ends_prefix"
        starts_last2 = f"{prefix}_starts_last2"
        ends_last2 = f"{prefix}_ends_last2"
        starts_out2 = f"{prefix}_starts_out2"
        ends_out2 = f"{prefix}_ends_out2"
        axes0 = f"{prefix}_axes0"
        initializers.extend(
            [
                numpy_helper.from_array(np.array([-1], dtype="int64"), minus1),
                numpy_helper.from_array(np.array([0], dtype="int64"), starts_prefix),
                numpy_helper.from_array(np.array([r - 2], dtype="int64"), ends_prefix),
                numpy_helper.from_array(np.array([r - 2], dtype="int64"), starts_last2),
                numpy_helper.from_array(np.array([r], dtype="int64"), ends_last2),
                numpy_helper.from_array(np.array([1], dtype="int64"), starts_out2),
                numpy_helper.from_array(np.array([3], dtype="int64"), ends_out2),
                numpy_helper.from_array(np.array([0], dtype="int64"), axes0),
            ]
        )
        shape_b = f"{prefix}_shape_b"
        b_prefix = f"{prefix}_b_prefix"
        b_last2 = f"{prefix}_b_last2"
        b_flat_shape = f"{prefix}_b_flat_shape"
        b_flat = f"{prefix}_b_flat"
        mm_flat_out = f"{prefix}_mm_flat"
        flat_shape = f"{prefix}_flat_shape"
        out_last2 = f"{prefix}_out_last2"
        y_shape = f"{prefix}_y_shape"
        new_nodes = [
            helper.make_node("Shape", [b_name], [shape_b], name=f"{prefix}_ShapeB"),
            helper.make_node("Slice", [shape_b, starts_prefix, ends_prefix, axes0], [b_prefix], name=f"{prefix}_SliceBPrefix"),
            helper.make_node("Slice", [shape_b, starts_last2, ends_last2, axes0], [b_last2], name=f"{prefix}_SliceBLast2"),
            helper.make_node("Concat", [minus1, b_last2], [b_flat_shape], name=f"{prefix}_ConcatBFlatShape", axis=0),
            helper.make_node("Reshape", [b_name, b_flat_shape], [b_flat], name=f"{prefix}_ReshapeB"),
            helper.make_node("MatMul", [a_name, b_flat], [mm_flat_out], name=f"{prefix}_MatMulFlat"),
            helper.make_node("Shape", [mm_flat_out], [flat_shape], name=f"{prefix}_ShapeFlat"),
            helper.make_node("Slice", [flat_shape, starts_out2, ends_out2, axes0], [out_last2], name=f"{prefix}_SliceOutLast2"),
            helper.make_node("Concat", [b_prefix, out_last2], [y_shape], name=f"{prefix}_ConcatYShape", axis=0),
            helper.make_node("Reshape", [mm_flat_out, y_shape], [out_name], name=f"{prefix}_ReshapeY"),
        ]
        out_nodes.extend(new_nodes)
        transformed.append(
            {
                "name": node.name,
                "a": a_name,
                "b": b_name,
                "a_rank": a_rank,
                "b_rank": b_rank,
                "out": out_name,
            }
        )

    new_graph = helper.make_graph(
        out_nodes,
        inferred.graph.name or "lama-manga-dml",
        list(inferred.graph.input),
        list(inferred.graph.output),
        initializer=initializers,
        value_info=[v for v in inferred.graph.value_info if v.name not in {t["out"] for t in transformed}],
    )
    new_model = helper.make_model(new_graph, opset_imports=list(inferred.opset_import), ir_version=inferred.ir_version)
    new_model.producer_name = inferred.producer_name
    new_model.producer_version = inferred.producer_version
    new_model.domain = inferred.domain
    new_model.model_version = inferred.model_version
    new_model.doc_string = inferred.doc_string
    new_model.metadata_props.extend(inferred.metadata_props)
    return new_model, transformed


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--src", default=DEFAULT_SRC)
    ap.add_argument("--dst", default=DEFAULT_DST)
    ap.add_argument("--verify", action="store_true")
    args = ap.parse_args()

    print("loading", args.src)
    model = onnx.load(args.src)
    print("loaded: nodes=%d initializers=%d size=%.1f MB" % (len(model.graph.node), len(model.graph.initializer), os.path.getsize(args.src) / 1e6))
    new_model, transformed = transform(model)
    print("transformed MatMul nodes:", len(transformed))
    for t in transformed[:5]:
        print("  ", t)
    if len(transformed) != 144:
        print("WARNING: expected 144 transformed MatMuls, got", len(transformed))
    onnx.checker.check_model(new_model)
    print("checker OK; new nodes=%d initializers=%d" % (len(new_model.graph.node), len(new_model.graph.initializer)))
    onnx.save(new_model, args.dst)
    size = os.path.getsize(args.dst)
    sha = hashlib.sha256(open(args.dst, "rb").read()).hexdigest()
    print("saved", args.dst, "size=", size, "sha256=", sha)

    if args.verify:
        import numpy as np
        import onnxruntime as ort

        print("verifying CPU equivalence (original vs patched)...")
        so = ort.SessionOptions()
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        so.intra_op_num_threads = 8
        s_orig = ort.InferenceSession(args.src, sess_options=so, providers=["CPUExecutionProvider"])
        s_new = ort.InferenceSession(args.dst, sess_options=so, providers=["CPUExecutionProvider"])
        rng = np.random.default_rng(20261230)
        img = rng.random((1, 3, 512, 512), dtype=np.float32)
        mask = np.zeros((1, 1, 512, 512), dtype=np.float32)
        mask[:, :, 100:300, 150:350] = 1.0
        inp = np.concatenate([img * (1 - mask), mask], axis=1).astype(np.float32)
        out1 = s_orig.run(None, {"input": inp})[0]
        out2 = s_new.run(None, {"input": inp})[0]
        diff = np.abs(out1 - out2)
        print("shapes:", out1.shape, out2.shape, "dtypes:", out1.dtype, out2.dtype)
        print("max_abs_diff:", float(diff.max()), "mean_abs_diff:", float(diff.mean()), "orig_range:", float(out1.min()), float(out1.max()))
        assert out1.shape == out2.shape
        assert float(diff.max()) < 1e-3, "CPU outputs diverged"


if __name__ == "__main__":
    main()
