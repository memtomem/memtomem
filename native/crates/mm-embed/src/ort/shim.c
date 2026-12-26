// A narrow C surface over the ONNX Runtime C API, so the Rust side does not mirror its
// several-hundred-entry function table.
#include <stdint.h>
#include <stdlib.h>
#include <string.h>
#include "onnxruntime_c_api.h"

typedef struct mm_session {
  OrtSession* session;
  OrtMemoryInfo* memory;
} mm_session;

static const OrtApi* api(void) { return OrtGetApiBase()->GetApi(ORT_API_VERSION); }

const char* mm_ort_version(void) { return OrtGetApiBase()->GetVersionString(); }

// Copies the status message into `err` and releases the status. Returns 1 on error.
static int failed(const OrtApi* a, OrtStatus* status, char* err, size_t err_len) {
  if (status == NULL) return 0;
  const char* message = a->GetErrorMessage(status);
  if (err_len > 0) {
    size_t n = strlen(message);
    if (n >= err_len) n = err_len - 1;
    memcpy(err, message, n);
    err[n] = 0;
  }
  a->ReleaseStatus(status);
  return 1;
}

int mm_ort_env(int disable_telemetry, OrtEnv** out, char* err, size_t err_len) {
  const OrtApi* a = api();
  if (a == NULL) {
    if (err_len > 0) err[0] = 0;
    return 1;
  }
  if (failed(a, a->CreateEnv(ORT_LOGGING_LEVEL_ERROR, "memtomem", out), err, err_len)) return 1;
  if (disable_telemetry) return failed(a, a->DisableTelemetryEvents(*out), err, err_len);
  return 0;
}

// `threads` 0 keeps the runtime's default, as FastEmbed's `threads=None` does.
int mm_ort_open(OrtEnv* env, const ORTCHAR_T* path, int threads, int arena, mm_session** out,
                char* err, size_t err_len) {
  const OrtApi* a = api();
  OrtSessionOptions* options = NULL;
  mm_session* s = calloc(1, sizeof(mm_session));
  if (s == NULL) return 1;
  if (failed(a, a->CreateSessionOptions(&options), err, err_len)) goto fail;
  if (failed(a, a->SetSessionGraphOptimizationLevel(options, ORT_ENABLE_ALL), err, err_len)) goto fail;
  if (threads > 0) {
    if (failed(a, a->SetIntraOpNumThreads(options, threads), err, err_len)) goto fail;
    if (failed(a, a->SetInterOpNumThreads(options, threads), err, err_len)) goto fail;
  }
  if (!arena && failed(a, a->DisableCpuMemArena(options), err, err_len)) goto fail;
  if (failed(a, a->CreateSession(env, path, options, &s->session), err, err_len)) goto fail;
  if (failed(a, a->CreateCpuMemoryInfo(OrtArenaAllocator, OrtMemTypeDefault, &s->memory), err, err_len)) goto fail;
  a->ReleaseSessionOptions(options);
  *out = s;
  return 0;
fail:
  if (options) a->ReleaseSessionOptions(options);
  if (s->session) a->ReleaseSession(s->session);
  free(s);
  return 1;
}

void mm_ort_close(mm_session* s) {
  const OrtApi* a = api();
  if (s == NULL) return;
  a->ReleaseMemoryInfo(s->memory);
  a->ReleaseSession(s->session);
  free(s);
}

// Calls `visit(ctx, name)` for every input (`outputs` 0) or output (`outputs` 1).
int mm_ort_names(mm_session* s, int outputs, void (*visit)(void*, const char*), void* ctx,
                 char* err, size_t err_len) {
  const OrtApi* a = api();
  OrtAllocator* allocator = NULL;
  size_t count = 0;
  if (failed(a, a->GetAllocatorWithDefaultOptions(&allocator), err, err_len)) return 1;
  if (failed(a, outputs ? a->SessionGetOutputCount(s->session, &count)
                        : a->SessionGetInputCount(s->session, &count), err, err_len)) return 1;
  for (size_t i = 0; i < count; i++) {
    char* name = NULL;
    if (failed(a, outputs ? a->SessionGetOutputName(s->session, i, allocator, &name)
                          : a->SessionGetInputName(s->session, i, allocator, &name), err, err_len)) return 1;
    visit(ctx, name);
    (void)failed(a, a->AllocatorFree(allocator, name), err, 0);
  }
  return 0;
}

typedef struct mm_input {
  const char* name;
  void* data;
  size_t bytes;
  int64_t rows;
  int64_t cols;
  int is_float;
} mm_input;

enum { MM_MAX_INPUTS = 8, MM_MAX_DIMS = 4 };

// Runs one output and hands its float data to `visit` before the tensor is released.
int mm_ort_run(mm_session* s, const mm_input* inputs, size_t n, const char* output,
               void (*visit)(void*, const float*, const int64_t*, size_t), void* ctx,
               char* err, size_t err_len) {
  const OrtApi* a = api();
  const char* names[MM_MAX_INPUTS];
  OrtValue* values[MM_MAX_INPUTS] = {0};
  OrtValue* result = NULL;
  OrtTensorTypeAndShapeInfo* info = NULL;
  int rc = 1;
  if (n > MM_MAX_INPUTS) {
    if (err_len > 0) err[0] = 0;
    return 1;
  }
  for (size_t i = 0; i < n; i++) {
    int64_t shape[2] = {inputs[i].rows, inputs[i].cols};
    names[i] = inputs[i].name;
    if (failed(a, a->CreateTensorWithDataAsOrtValue(
                      s->memory, inputs[i].data, inputs[i].bytes, shape, 2,
                      inputs[i].is_float ? ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT
                                         : ONNX_TENSOR_ELEMENT_DATA_TYPE_INT64,
                      &values[i]), err, err_len)) goto done;
  }
  if (failed(a, a->Run(s->session, NULL, names, (const OrtValue* const*)values, n, &output, 1, &result),
             err, err_len)) goto done;
  {
    int64_t dims[MM_MAX_DIMS];
    size_t rank = 0;
    ONNXTensorElementDataType type;
    float* data = NULL;
    if (failed(a, a->GetTensorTypeAndShape(result, &info), err, err_len)) goto done;
    if (failed(a, a->GetTensorElementType(info, &type), err, err_len)) goto done;
    if (failed(a, a->GetDimensionsCount(info, &rank), err, err_len)) goto done;
    if (type != ONNX_TENSOR_ELEMENT_DATA_TYPE_FLOAT || rank > MM_MAX_DIMS) {
      static const char message[] = "the model's output is not a float tensor";
      if (err_len >= sizeof message) memcpy(err, message, sizeof message);
      goto done;
    }
    if (failed(a, a->GetDimensions(info, dims, rank), err, err_len)) goto done;
    if (failed(a, a->GetTensorMutableData(result, (void**)&data), err, err_len)) goto done;
    visit(ctx, data, dims, rank);
    rc = 0;
  }
done:
  if (info) a->ReleaseTensorTypeAndShapeInfo(info);
  if (result) a->ReleaseValue(result);
  for (size_t i = 0; i < n; i++)
    if (values[i]) a->ReleaseValue(values[i]);
  return rc;
}
