//! ONNX Runtime with the session options FastEmbed sets.
#![cfg_attr(not(mm_ort), allow(dead_code))]

use std::path::Path;

/// One 2-D input. Empty modality features are the only float inputs a model here takes.
pub enum Input<'a> {
    Int64 {
        name: &'a str,
        data: &'a mut [i64],
        rows: usize,
        cols: usize,
    },
    EmptyFloat {
        name: &'a str,
        cols: usize,
    },
}

/// A float output copied out of the runtime.
#[derive(Debug, Clone, PartialEq)]
pub struct Tensor {
    pub data: Vec<f32>,
    pub shape: Vec<usize>,
}

#[derive(Debug, Clone, Copy)]
pub struct SessionOptions {
    /// 0 keeps the runtime's default (all physical cores).
    pub threads: usize,
    pub cpu_mem_arena: bool,
}

#[cfg(mm_ort)]
pub use linked::{Session, available, version};
#[cfg(not(mm_ort))]
pub use missing::{Session, available, version};

#[cfg(mm_ort)]
mod linked {
    use super::{Input, Path, SessionOptions, Tensor};
    use std::ffi::{CStr, CString, c_char, c_int, c_void};
    use std::sync::OnceLock;

    #[repr(C)]
    struct RawInput {
        name: *const c_char,
        data: *mut c_void,
        bytes: usize,
        rows: i64,
        cols: i64,
        is_float: c_int,
    }

    #[cfg(windows)]
    type PathChar = u16;
    #[cfg(not(windows))]
    type PathChar = c_char;

    type NameVisitor = extern "C" fn(*mut c_void, *const c_char);
    type OutputVisitor = extern "C" fn(*mut c_void, *const f32, *const i64, usize);

    unsafe extern "C" {
        fn mm_ort_version() -> *const c_char;
        fn mm_ort_env(off: c_int, out: *mut *mut c_void, err: *mut c_char, len: usize) -> c_int;
        fn mm_ort_open(
            env: *mut c_void,
            path: *const PathChar,
            threads: c_int,
            arena: c_int,
            out: *mut *mut c_void,
            err: *mut c_char,
            len: usize,
        ) -> c_int;
        fn mm_ort_close(session: *mut c_void);
        fn mm_ort_names(
            session: *mut c_void,
            outputs: c_int,
            visit: NameVisitor,
            ctx: *mut c_void,
            err: *mut c_char,
            len: usize,
        ) -> c_int;
        fn mm_ort_run(
            session: *mut c_void,
            inputs: *const RawInput,
            count: usize,
            output: *const c_char,
            visit: OutputVisitor,
            ctx: *mut c_void,
            err: *mut c_char,
            len: usize,
        ) -> c_int;
    }

    /// Runs `call` with an error buffer and turns a non-zero result into its text.
    fn check(call: impl FnOnce(*mut c_char, usize) -> c_int) -> Result<(), String> {
        let mut buffer = vec![0u8; 4096];
        if call(buffer.as_mut_ptr().cast(), buffer.len()) == 0 {
            return Ok(());
        }
        let text = CStr::from_bytes_until_nul(&buffer)
            .map(|s| s.to_string_lossy().into_owned())
            .unwrap_or_default();
        Err(if text.is_empty() {
            "ONNX Runtime reported no reason".into()
        } else {
            text
        })
    }

    /// `ORT_DISABLE_TELEMETRY` set to a falsy value is the user's opt-in; anything else is off.
    fn telemetry_off() -> bool {
        match std::env::var("ORT_DISABLE_TELEMETRY") {
            Err(_) => true,
            Ok(raw) => !["", "0", "false", "no", "off"]
                .contains(&mm_core::py::strip(&raw).to_lowercase().as_str()),
        }
    }

    struct Env(*mut c_void);
    // SAFETY: an OrtEnv is documented as usable from any thread and is never released here.
    unsafe impl Send for Env {}
    unsafe impl Sync for Env {}

    fn env() -> Result<*mut c_void, String> {
        static ENV: OnceLock<Result<Env, String>> = OnceLock::new();
        ENV.get_or_init(|| {
            let mut out = std::ptr::null_mut();
            // SAFETY: `out` and the error buffer outlive the call.
            check(|e, n| unsafe { mm_ort_env(telemetry_off().into(), &mut out, e, n) })?;
            Ok(Env(out))
        })
        .as_ref()
        .map(|env| env.0)
        .map_err(Clone::clone)
    }

    pub fn available() -> bool {
        true
    }

    pub fn version() -> String {
        // SAFETY: the runtime returns a static string.
        unsafe { CStr::from_ptr(mm_ort_version()) }
            .to_string_lossy()
            .into_owned()
    }

    pub struct Session {
        raw: *mut c_void,
        inputs: Vec<String>,
        outputs: Vec<String>,
    }
    // SAFETY: OrtSession::Run may be called from several threads; the pointer has one owner.
    unsafe impl Send for Session {}
    unsafe impl Sync for Session {}

    impl Drop for Session {
        fn drop(&mut self) {
            // SAFETY: `raw` came from mm_ort_open and is closed once.
            unsafe { mm_ort_close(self.raw) }
        }
    }

    extern "C" fn push_name(ctx: *mut c_void, name: *const c_char) {
        // SAFETY: `names` passes a live Vec<String>, and the runtime a NUL-terminated name.
        unsafe {
            (*ctx.cast::<Vec<String>>()).push(CStr::from_ptr(name).to_string_lossy().into_owned())
        }
    }

    extern "C" fn copy_output(ctx: *mut c_void, data: *const f32, dims: *const i64, rank: usize) {
        // SAFETY: `run` passes a live Option<Tensor>; the runtime owns `dims[..rank]` and a
        // buffer of their product until this returns.
        unsafe {
            let shape: Vec<usize> = (0..rank)
                .map(|i| usize::try_from(*dims.add(i)).unwrap_or(0))
                .collect();
            let len = shape.iter().product();
            let data = if len == 0 {
                Vec::new()
            } else {
                std::slice::from_raw_parts(data, len).to_vec()
            };
            *ctx.cast::<Option<Tensor>>() = Some(Tensor { data, shape });
        }
    }

    impl Session {
        pub fn open(path: &Path, options: SessionOptions) -> Result<Self, String> {
            #[cfg(windows)]
            let path: Vec<u16> = {
                use std::os::windows::ffi::OsStrExt;
                path.as_os_str().encode_wide().chain(Some(0)).collect()
            };
            #[cfg(not(windows))]
            let path = {
                use std::os::unix::ffi::OsStrExt;
                CString::new(path.as_os_str().as_bytes()).map_err(|e| e.to_string())?
            };
            let env = env()?;
            let threads = c_int::try_from(options.threads).map_err(|e| e.to_string())?;
            let mut raw = std::ptr::null_mut();
            // SAFETY: every pointer outlives the call.
            check(|e, n| unsafe {
                mm_ort_open(
                    env,
                    path.as_ptr(),
                    threads,
                    options.cpu_mem_arena.into(),
                    &mut raw,
                    e,
                    n,
                )
            })?;
            let mut session = Session {
                raw,
                inputs: Vec::new(),
                outputs: Vec::new(),
            };
            session.inputs = session.names(false)?;
            session.outputs = session.names(true)?;
            Ok(session)
        }

        fn names(&self, outputs: bool) -> Result<Vec<String>, String> {
            let mut names: Vec<String> = Vec::new();
            let ctx = (&raw mut names).cast();
            // SAFETY: `push_name` only casts `ctx` back to the Vec it points at.
            check(|e, n| unsafe { mm_ort_names(self.raw, outputs.into(), push_name, ctx, e, n) })?;
            Ok(names)
        }

        pub fn has_input(&self, name: &str) -> bool {
            self.inputs.iter().any(|n| n == name)
        }

        /// The output FastEmbed reads: the named one, else the first.
        pub fn run(
            &self,
            inputs: &mut [Input<'_>],
            output: Option<&str>,
        ) -> Result<Tensor, String> {
            let output = match output {
                Some(name) if self.outputs.iter().any(|n| n == name) => name,
                Some(name) => return Err(format!("Output {name:?} not found in the model")),
                None => self.outputs.first().ok_or("the model has no output")?,
            };
            let output = CString::new(output).map_err(|e| e.to_string())?;
            let mut names = Vec::with_capacity(inputs.len());
            let mut raw = Vec::with_capacity(inputs.len());
            let mut nothing = [0f32; 1];
            for input in inputs {
                let (name, data, bytes, rows, cols, is_float) = match input {
                    Input::Int64 {
                        name,
                        data,
                        rows,
                        cols,
                    } => {
                        if data.len() != *rows * *cols {
                            return Err(format!("input {name} is not {rows}x{cols}"));
                        }
                        (
                            *name,
                            data.as_mut_ptr().cast(),
                            size_of_val(&**data),
                            *rows,
                            *cols,
                            0,
                        )
                    }
                    Input::EmptyFloat { name, cols } => {
                        (*name, nothing.as_mut_ptr().cast(), 0, 0, *cols, 1)
                    }
                };
                let name = CString::new(name).map_err(|e| e.to_string())?;
                raw.push(RawInput {
                    name: name.as_ptr(),
                    data,
                    bytes,
                    rows: rows as i64,
                    cols: cols as i64,
                    is_float,
                });
                names.push(name);
            }
            let mut tensor: Option<Tensor> = None;
            let ctx = (&raw mut tensor).cast();
            // SAFETY: the inputs, their names and `tensor` outlive the call.
            check(|e, n| unsafe {
                mm_ort_run(
                    self.raw,
                    raw.as_ptr(),
                    raw.len(),
                    output.as_ptr(),
                    copy_output,
                    ctx,
                    e,
                    n,
                )
            })?;
            tensor.ok_or_else(|| "the model returned no output".into())
        }
    }
}

#[cfg(not(mm_ort))]
mod missing {
    use super::{Input, Path, SessionOptions, Tensor};

    pub fn available() -> bool {
        false
    }

    pub fn version() -> String {
        String::new()
    }

    pub struct Session;

    impl Session {
        pub fn open(_: &Path, _: SessionOptions) -> Result<Self, String> {
            Err("this build has no ONNX Runtime".into())
        }

        pub fn has_input(&self, _: &str) -> bool {
            false
        }

        pub fn run(&self, _: &mut [Input<'_>], _: Option<&str>) -> Result<Tensor, String> {
            Err("this build has no ONNX Runtime".into())
        }
    }
}
