// The runtime's own sink calls NSLog, whose string constant keeps the linker from loading
// Foundation late, and loading it at every start costs as much as a small search. This object is
// linked before the runtime's archive, so the member that defines the class there is left out.
// Nothing is lost: every error the runtime logs is also in the status that its call returns.

#include <chrono>
#include <string>

namespace onnxruntime::logging {

class Capture;
using Timestamp = std::chrono::time_point<std::chrono::system_clock>;

struct ISink {
  virtual ~ISink() = default;
  virtual void SendImpl(const Timestamp&, const std::string&, const Capture&) = 0;
};

class AppleLogSink : public ISink {
  void SendImpl(const Timestamp&, const std::string&, const Capture&) override;
};

void AppleLogSink::SendImpl(const Timestamp&, const std::string&, const Capture&) {}

}  // namespace onnxruntime::logging
