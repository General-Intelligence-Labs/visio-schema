// The one COBS encoder, shared by CobsEncode and the stream framer. Not part of
// the installed API. Kept apart from internal.hpp so consumers that compile only
// cobs.cc need no generated nanopb headers.
#pragma once

#include <cstddef>
#include <cstdint>
#include <cstring>
#include <vector>

namespace visio_schema::wire::detail {

// COBS-encodes a stream of pieces, appended to `out`, as if they were one
// buffer. Canonical: a trailing full 0xFF block emits no empty block after it
// (docs/protocol/framing.md §3.2), which keeps it byte-identical to the
// reference COBS the Python side uses. Zero-free runs are found with memchr and
// appended whole, so a byte costs about one read and one write rather than a
// branch. Reserve `out` for the worst case — n + n/254 + 1 more bytes — and
// nothing reallocates.
class CobsWriter {
 public:
  explicit CobsWriter(std::vector<std::uint8_t>& out)
      : out_(out), code_at_(out.size()) {
    out_.push_back(0);  // the first block's code byte, patched on close
  }

  void Put(const std::uint8_t* data, std::size_t n) {
    while (n > 0) {
      const std::size_t room = 0xFF - code_;  // bytes left before the block is full
      const std::size_t lim = n < room ? n : room;
      const auto* zero = static_cast<const std::uint8_t*>(std::memchr(data, 0, lim));
      const std::size_t run = zero ? static_cast<std::size_t>(zero - data) : lim;
      out_.insert(out_.end(), data, data + run);
      code_ = static_cast<std::uint8_t>(code_ + run);
      data += run;
      n -= run;
      if (zero) {  // the zero closes the block and opens the next
        Close();
        block_open_ = true;
        ++data;
        --n;
      } else if (code_ == 0xFF) {  // a full block closes; the next is speculative
        Close();
        block_open_ = false;
      } else if (run > 0) {
        block_open_ = true;
      }
    }
  }

  // Closes the last block. Appends no frame delimiter.
  void Finish() {
    if (block_open_) {
      out_[code_at_] = code_;
    } else {
      out_.pop_back();  // the speculative empty block after a trailing 0xFF flush
    }
  }

 private:
  void Close() {
    out_[code_at_] = code_;
    code_at_ = out_.size();
    out_.push_back(0);
    code_ = 1;
  }

  std::vector<std::uint8_t>& out_;
  std::size_t code_at_;
  std::uint8_t code_ = 1;
  bool block_open_ = true;
};

}  // namespace visio_schema::wire::detail
