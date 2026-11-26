ARG REVIEW_BASE=tpctf2026-oi-review:2026-11-20
FROM ${REVIEW_BASE}

COPY archive_evidence.py review_inputs.py review.py check_review.py /archive/oi-review/analysis/
COPY prompts/review.md prompts/practice.md prompts/competition.md /archive/oi-review/analysis/prompts/

WORKDIR /archive/oi-review/analysis
USER 65532:65532
ENTRYPOINT ["python3", "-E", "-s", "-B", "/archive/oi-review/analysis/review.py"]
CMD ["--help"]
