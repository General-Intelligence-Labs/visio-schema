// Endpoint — an ACTIVE OBJECT: one self-contained, self-threaded connection.
//
// Each endpoint owns its concurrency. Start() spawns the endpoint's own I/O
// thread; the endpoint does its own fd polling, outbound queueing (bounded, per
// WritePolicy), blocking writes, blocking reads, and reconnect — none of it on
// the caller's thread. The bus is therefore a thin router with no I/O threads of
// its own: it Send()s to sinks (a thread-safe, non-blocking enqueue) and receives
// inbound via the on_inbound callback the endpoint invokes from its OWN thread.
//
//   Start(on_inbound, on_closed): spawn the I/O thread. on_inbound(msg, this) is
//     called from that thread for each decoded inbound message; on_closed(this)
//     is called once if a FIXED link hits EOF (the owner then detaches it).
//     Reopenable endpoints self-heal and never call on_closed. A write-only sink
//     (e.g. the recorder) ignores both callbacks.
//   Send(msg): thread-safe, non-blocking — enqueue for sending; the endpoint's
//     own thread performs the actual (possibly blocking) write. Sheds per its
//     WritePolicy on a full/stalled link; never blocks the caller.
//   Stop(): stop + join the I/O thread, close the link. Idempotent.
//
// Lives in visio-schema so a schema-only user can run one stream with no bus.
#pragma once

#include <cstddef>
#include <functional>
#include <memory>
#include <stdexcept>

#include "visio_schema/transport/drop_evidence.hpp"
#include "visio_schema/transport/stream_policy.hpp"
#include "visio_schema/wire/message.hpp"
#include "visio_schema/wire/time.hpp"

namespace visio_schema::transport {

using visio_schema::wire::Message;

// Thrown by the byte/link layer when a connection breaks (EOF, broken pipe).
// Surfaced to the endpoint's own thread, which either self-heals (reopenable) or
// reports it via on_closed (fixed link).
class EndpointClosed : public std::runtime_error {
 public:
  using std::runtime_error::runtime_error;
};

class Endpoint {
 public:
  enum class SendResult { Accepted, Backpressure, Closed, Unsupported };
  static constexpr std::size_t kReliableQueueBytes = 8 * 1024;
  // Invoked from the endpoint's OWN thread for each decoded inbound message.
  using InboundFn = std::function<void(Message, Endpoint*)>;
  // Invoked from the endpoint's OWN thread once a fixed link hits EOF.
  using ClosedFn = std::function<void(Endpoint*)>;
  using DropObserver = std::function<void(const DropNotice&)>;

  virtual ~Endpoint() = default;

  // Spawn the endpoint's I/O thread. Either callback may be empty.
  virtual void Start(InboundFn on_inbound, ClosedFn on_closed) = 0;

  // Setup-only, before each Start. I/O invokes the passive observer outside
  // transport locks. It must not acquire the bus dispatch lock, block, or
  // retain an endpoint/writer owner, or throw. Stop joins it before context
  // teardown.
  virtual void SetDropObserver(std::uint64_t, DropObserver) {}

  // Thread-safe, non-blocking enqueue for sending (drains on the endpoint's thread).
  virtual void Send(const Message& msg) = 0;

  using TimedFinalize = std::function<void(Message&, std::int64_t)>;
  using TimedSent = std::function<void(std::int64_t)>;
  // Framed transports defer finalization to the first successful write. An
  // in-process endpoint's delivery edge is Send itself. Callbacks must not
  // acquire the bus dispatch lock; a real transport invokes them on its I/O
  // thread, including after the caller has returned.
  virtual void SendTimed(Message msg, TimedFinalize finalize, TimedSent sent) {
    const auto now = visio_schema::MonotonicNs();
    finalize(msg, now);
    if (sent) sent(now);
    Send(msg);
  }

  // Solicited finite responses bypass preview shedding. A full lane refuses
  // the new frame without discarding earlier data; the producer retries later.
  virtual bool SupportsReliable() const { return false; }
  virtual SendResult TrySendReliable(const Message&) { return SendResult::Unsupported; }
  // Internal finite-transfer identity. Zero means unknown/down/unsupported.
  // A producer captures once and admits every piece against that same open.
  // Valid tickets exclude UINT64_MAX (saturation stays diagnostic-only).
  // Invalid, stale or down tickets return Closed without admitting a frame.
  virtual std::uint64_t ReliableGeneration() const { return 0; }
  virtual SendResult TrySendReliableAt(std::uint64_t, const Message&) {
    return SendResult::Unsupported;
  }
  // Preserve any partially transmitted COBS frame; discard only queued work.
  virtual void DiscardReliable() {}

  // Enqueue N messages as ONE unit of work, for a producer that already knows it
  // has a group (one collector drain, one bundle period). The default is the
  // obvious loop, so no endpoint has to implement it and none changes behaviour
  // — a recording sink keeps every message by taking it unchanged.
  //
  // An implementation should do per-GROUP whatever it would otherwise repeat per
  // message. For a framed endpoint that is the I/O-thread wake, and it is the
  // whole reason this exists; FramedFdEndpoint::SendBatch says why.
  virtual void SendBatch(const Message* msgs, std::size_t n) {
    for (std::size_t i = 0; i < n; ++i) Send(msgs[i]);
  }

  // Stop + join the I/O thread and close the link. Idempotent.
  virtual void Stop() = 0;

  // Install this sink's per-connection delivery filter (transport/stream_policy.hpp).
  // nullptr / never-called = deliver everything at full rate, which is why a
  // client that never asks — including one recording from the live stream —
  // stays lossless.
  //
  // A RECORDING sink must never override this. The MCAP writer takes the base
  // no-op, so a viewer thinning its own preview cannot thin the capture: that
  // separation is the whole reason the filter lives per-endpoint, not per-device.
  virtual void SetStreamPolicy(
      std::shared_ptr<const ResolvedStreamPolicy> /*policy*/) {}

  // Drop this sink's QUEUED bulk frames at the next frame boundary, keeping the
  // link and all control traffic intact. For a viewer that has just started
  // decoding: the backlog is pre-join video it can never use, and it only delays
  // the keyframe the viewer is actually waiting for. A recording sink ignores
  // this — it must keep every frame. Default: no-op.
  virtual void RequestBulkFlush() {}

  // Pre-arm the keyframes-only congestion tier (see FramedFdEndpoint) as if
  // an eviction had just fired. For an owner that watched the PREVIOUS link
  // on this leg wedge (stall/churn moments ago): a fresh connection made
  // during ongoing congestion starts thinned instead of re-learning the
  // congestion by losing frames at full rate. Self-healing — a healthy leg
  // resumes at the first keyframe after the hold. Default: no-op (an
  // endpoint without the tier has nothing to arm).
  virtual void RequestVideoDegrade() {}

  // The peer has accepted nothing for the endpoint's no-progress window while
  // bytes were pending (see FramedFdEndpoint::stalled). A stalled sink is
  // connected but consuming nothing — producers may stop generating work for
  // it. Default false: an endpoint with no outbox (a recording sink) is never
  // "stalled", so it keeps counting as a consumer.
  virtual bool Stalled() const { return false; }

  // Would this sink consume `stream_id` right now? The question a producer asks
  // before deciding NOTHING needs a stream (visio's Bus::AnySinkWants — a device
  // parks its cameras when no sink wants their video). Called under the same
  // serialization as Send().
  //
  // The default answers yes while the sink is consuming. That is the fail-safe
  // direction on purpose: a kind of sink that never answers is still counted,
  // so a new consumer can cost a producer work it did not need, never data it
  // did. A sink narrows it only with the rule it actually delivers by.
  virtual bool WantsStream(std::uint32_t /*stream_id*/) const {
    return !Stalled();
  }
};

}  // namespace visio_schema::transport
