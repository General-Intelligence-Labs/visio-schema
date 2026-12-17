# R2 Ingest: CRC-64/NVME and firmware upgrades

This addendum to [Ingest API](ingest-api.md) §§2.1, 4.4 and 4.5 extends
`visio-ingest/1` for Cloudflare R2. Deploy support in the service and its
delivery pipeline before upgrading clients. Other stores keep their existing
rules. No new request, endpoint or signature algorithm is needed.

## File declarations

New R2 uploads declare `name`, `bytes` and `crc64nvme` for every recording
file and for `metadata_file`, including single PUTs. Omit the JSON key
`md5` altogether. The checksum covers the exact uploaded bytes (including
encryption, if present), encoded as canonical Base64 of eight big-endian
bytes. For example, these fields of a commit describe the nine ASCII bytes
`123456789` and the two bytes `{}`, both without a trailing newline:

```json
{
  "parts": [
    {"name": "ego_0000.mcap", "bytes": 9, "crc64nvme": "rosUhgp5mIg="}
  ],
  "metadata_file": {
    "name": "session.json", "bytes": 2, "crc64nvme": "Sv1wpwepjTw="
  }
}
```

Check each file independently. An old MD5-only file follows §4.5. For
either CRC-only or MD5 plus CRC, verify size and the native full-object
CRC-64/NVME. Never infer the checksum from user metadata or a multipart
ETag. For a single PUT without a native checksum, stream the stored bytes
to verify size and CRC; reuse the read of `session.json`. If verification
cannot finish in the response budget, return `pending`. A verified
difference is a mismatch. Never sign for a file on size alone.

## Receipts and retries

Keep the §4.5 digest layout. An omitted MD5 leaves its field empty
**in the digest line**, including both colons. For the example the only
line, terminated by LF, is:

```text
ego_0000.mcap:9::CRC64NVME:rosUhgp5mIg=
```

The resulting `content_digest` is
`bff6de34b1f228416d073e358f87518a55b48bd47eccff83da889ced1e54989b`.
Verify `session.json` before signing but keep it out of the recording
digest. Never insert an MD5 learned by the service into a CRC-only line.

An upgrade can happen between files of one recording. Keep its session key
and all valid earlier proofs, including MD5-only and MD5 plus CRC. Send
previously queued files using the new format regardless of recording date.
Resume an unfinished upload against its original source and destination;
verify the completed object before declaring it. If all files have landed,
retry the commit with the saved proofs. A valid signed receipt stays valid.

For a repeat commit compare the complete file set, sizes and available
proofs, including the metadata file. A changed checksum is a conflict.
When declarations have no common checksum, establish the missing link
against the original verified content before accepting equivalence.
For an equivalent session sign the verified declaration the caller sent,
bound to the current upload ID. Do not deliver the session again.

[Golden vectors](../../tests/golden/ingest_vectors.txt) give the exact
lines, digest and receipt for `crc_only` and for `upgrade`, a single
session containing all three proof formats.
