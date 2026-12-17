# pgvector 0.8.2-pg18-trixie and PGroonga 4.0.6-debian-18 both use PGDG 18 on Debian 13.
ARG VECTOR_SHA=sha256:b7337db8fe39d12fe8ecb0003c72680f24479813a744b43154eee6f2eab5a5f3
ARG GROONGA_SHA=sha256:0e99d25176bb5184529983ac5865e1856dafc8ba651bdf8e557ca8f2e772c534
FROM pgvector/pgvector@${VECTOR_SHA} AS vector
FROM groonga/pgroonga@${GROONGA_SHA}

COPY --from=vector /usr/lib/postgresql/18/lib/vector.so /usr/lib/postgresql/18/lib/
COPY --from=vector /usr/share/postgresql/18/extension/vector* /usr/share/postgresql/18/extension/
