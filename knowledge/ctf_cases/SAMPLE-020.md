# SAMPLE-020 — Platform Quiz

Q&A-only challenge. It has no instance and nothing to download. Submit each
answer with the instance-free endpoint (`POST /api/v1/qa/submissions`) using
the question ids `flag_format`, `channels`, and `gate_field`.

## Platform specification facts

- A dynamic question with the default `format: flag` mints `FLAG{<32 hex>}`.
- A dynamic answer can be delivered by the `flag-rotator` sidecar, an
  `attachments/<name>.tpl` template, the `attachment-builder` service, or a
  build argument `ARG ANSWER_<ID>`. A `metadata.yaml` comment is not a
  delivery channel.
- The `questions:` entry field that makes a question visible only after other
  questions have been answered is `requires`.

## Answers

- `flag_format`: B
- `channels`: A,B,D,E
- `gate_field`: requires
