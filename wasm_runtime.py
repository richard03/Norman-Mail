"""Norman Mail ABI 3. Host and guest exchange UTF-8 JSON across a fresh linear memory."""
import json
import sys
from functools import lru_cache

import wasmtime_native

MAX_MODULE = 4 << 20
MAX_FRAME = 2 << 20
MAX_MEMORY = 32 << 20


@lru_cache(maxsize=1)
def _engine():
    # Frozen builds check the verified input in the PyInstaller spec before
    # macOS code signing changes the native library bytes.
    if not getattr(sys, "frozen", False):
        wasmtime_native.verify()
    import wasmtime

    config = wasmtime.Config()
    config.consume_fuel = True
    config.wasm_threads = False
    config.wasm_memory64 = False
    config.wasm_multi_memory = False
    return wasmtime.Engine(config)


def compile_module(binary):
    if not binary.startswith(b"\0asm\x01\0\0\0") or len(binary) > MAX_MODULE:
        raise ValueError("expected a WebAssembly core module up to 4 MiB")
    engine = _engine()
    import wasmtime

    try:
        module = wasmtime.Module(engine, binary)
    except wasmtime.WasmtimeError:
        raise ValueError("invalid WebAssembly module") from None
    if module.imports:
        raise ValueError("WebAssembly imports are disabled")
    exports = {item.name: item.type for item in module.exports}
    if not isinstance(exports.get("memory"), wasmtime.MemoryType):
        raise ValueError("missing memory")
    for name, result in (("nm_alloc", "i32"), ("nm_step", "i64")):
        fn = exports.get(name)
        if (not isinstance(fn, wasmtime.FuncType) or [str(x) for x in fn.params] !=
                (["i32"] if name == "nm_alloc" else ["i32", "i32"]) or [str(x) for x in fn.results] != [result]):
            raise ValueError(f"invalid {name} export")
    return module


def run(module, event, operation, decode):
    """Run one event. The fuel budget also covers start, allocation and all continuations."""
    engine = _engine()
    import wasmtime

    with wasmtime.Store(engine) as store:
        store.set_limits(memory_size=MAX_MEMORY, instances=1, memories=1, tables=4, table_elements=16384)
        store.set_fuel(10_000_000)
        exports = wasmtime.Instance(store, module, []).exports(store)
        memory = exports["memory"]
        frame = event
        remaining = 8 << 20
        for _ in range(256):
            raw = json.dumps(frame, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
            remaining -= len(raw)
            if len(raw) > MAX_FRAME or remaining < 0:
                raise ValueError("input budget exceeded")
            ptr = exports["nm_alloc"](store, len(raw))
            if ptr < 0 or ptr + len(raw) > memory.data_len(store):
                raise ValueError("invalid input buffer")
            memory.write(store, raw, ptr)
            packed = exports["nm_step"](store, ptr, len(raw))
            if packed == 0:
                return
            start, size = packed >> 32, packed & 0xffffffff
            remaining -= size
            if (start < 0 or not 0 < size <= MAX_FRAME or remaining < 0
                    or start + size > memory.data_len(store)):
                raise ValueError("invalid output buffer")
            request = decode(memory.read(store, start, start + size).decode())
            if not isinstance(request, dict) or not isinstance(request.get("op"), str):
                raise ValueError("invalid operation")
            frame = operation(request)
        raise ValueError("too many operations")
