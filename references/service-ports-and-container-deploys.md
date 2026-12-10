# Porting a service to Rust, measuring it, and shipping it as a container

Lessons from porting a small Python + Node HTTP service (a writing desk with a JSON-RPC/MCP
endpoint, SurrealDB storage and image handling) to one Rust binary, then deploying it as a
Heroku container. Generic content only; the project-specific incident is retained as evidence.

Evidence date: 2026-12-09. SurrealDB 3.2.4 and 4.0.1 (HTTP `/rpc`), Rust 1.98.1, hyper 1,
Heroku Cedar container runtime.

## 1. SurrealDB HTTP Basic costs a password check per request

**TESTED BEHAVIOR** on 3.2.4 and 4.0.1, local in-memory server, HTTP `/rpc`. Reproducer:
[`reproducers/http-auth-cost/measure.py`](../reproducers/http-auth-cost/measure.py).

Median of 30 sequential `RETURN 1` queries, two runs per version, 4-core Linux machine:

| SurrealDB | Basic, database user | Basic, root | Bearer token | One `signin` |
|---|--:|--:|--:|--:|
| 3.2.4 | 83–89 ms | 83–96 ms | 2.1–2.6 ms | 111–123 ms |
| 4.0.1 | 76–86 ms | 80–89 ms | 2.1–3.9 ms | 86–92 ms |

A Basic request costs about as much as a full `signin`, which is consistent with the server
verifying the password hash on every request. The algorithm and its parameters were not
checked against the source, so this file does not name them.

**Correction for agents:** a long-running service should `signin` once, keep the token, and
send `Authorization: Bearer <token>`. When a query answers 401, or with an error mentioning an
expired token, sign in again and retry that query once. HTTP Basic stays reasonable for one-shot
work such as a migration run (SKILL.md §4, *Migration credential security*), where one hash
check per statement batch does not matter.

Two details decide whether the token path is safe under load:

- **One sign-in for all requests in flight.** If each request that finds the token missing or
  refused signs in on its own, an expiry under load sends one password check per request: the
  cost this section is about, at the worst moment. Serialize sign-in behind a lock, and have each
  waiter first check whether another request already replaced the token it saw refused.
  **CASE-STUDY EVIDENCE**: 100 concurrent queries on a user with
  `DURATION FOR TOKEN 2s, FOR SESSION 2s` cost 1 sign-in at start and 1 after expiry. All 100
  returned `1` each time, on 3.2.4 and 4.0.1.
- **Retry only what never ran.** A 401, or an error saying the token expired, is SurrealDB
  refusing the request before it runs any statement, so sending it again is safe. A timeout or
  dropped connection is ambiguous: a write may have been committed. Report it as unavailable;
  never retry it blindly.

The reproducer checks every answer (`RETURN 1` with status OK) before counting its time, so an
authentication error, which is fast, cannot pass for a fast query.

**Case study:** with Basic on every query, a desk's database-bound requests (read a draft, list
drafts, validate) ran at 8–17 requests/s under 8 concurrent clients **in both the Python and the
Rust build**. A first benchmark therefore suggested those routes were "I/O-bound, no gain from
Rust". Once both builds used tokens, reading and listing drafts ran at 90–141 req/s (Python) and
300–533 req/s (Rust), and validation at 13–19 against 115–177 req/s. Before concluding that something is I/O-bound, find out what the I/O is.

Hosted SurrealDB (Surreal Cloud) refused HTTP Basic for a database user in the same project,
which already forced the token path there: **CASE-STUDY EVIDENCE**, not re-tested here.

## 2. Heroku runs a container's `CMD` through a shell

**VERIFIED API**: Heroku Dev Center, *Container Registry & Runtime (Docker Deploys)*, section
*Dockerfile Commands and Runtime*: CMD is always executed by a shell so that config vars reach the
process, and ENTRYPOINT defaults to `/bin/sh -c`. The same page says to use ENTRYPOINT for single
binaries or images without a shell.
https://devcenter.heroku.com/articles/container-registry-and-runtime

**Case study:** a `gcr.io/distroless/cc-debian12` image with an exec-form
`CMD ["/usr/local/bin/app", "serve"]`:

- ran fine under local `docker run`, which executes exec-form CMD directly;
- crashed on Heroku with `Error: No such file or directory`, exit status **126**, on every start;
- was fixed by adding a static shell, `COPY --from=busybox:1.37-musl /bin/busybox /bin/sh`
  (about 1 MB).

The documented alternative, an exec-form `ENTRYPOINT` without a shell, was **not tested** here.

**Rule:** test the image the way the platform starts it, not the way `docker run` does:

```sh
docker run --rm --user 54321:54321 --entrypoint /bin/sh IMAGE -c "/usr/local/bin/app serve"
```

The arbitrary `--user` also matters: Heroku runs the container as a non-root user and ignores
the Dockerfile's `USER` (same page, *Run the Image as a Non-Root User*). Writable state belongs
under `/tmp`.

## 3. Heroku's registry takes Docker V2 manifests only

**VERIFIED API**: same page, *Known Issues and Limitations*: Docker Image Manifest V2 Schema 2
only; OCI image manifests are not supported. Images must be x86_64.

Recent Docker and buildx produce OCI manifests and attestations by default. `docker push`
then fails with `unsupported`, and `heroku container:release` reports that the process is
"already running the specified docker image": **nothing was deployed, and no error says so**.
This build pushes a manifest Heroku accepts (**CASE-STUDY EVIDENCE**, Docker 29, buildx):

```sh
docker buildx build --provenance=false --sbom=false --platform linux/amd64 \
  --output "type=image,name=registry.heroku.com/APP/web,push=true,oci-mediatypes=false" .
```

After `container:release`, compare the release's image ID with the image you tested.

## 3a. Make these checks run, not just documented

**CASE-STUDY EVIDENCE.** A pre-deploy script can enforce §2 and §3 instead of relying on memory:

1. Before pushing, start the image as the platform will: `--user 54321:54321`, `PORT` set, CMD
   through `/bin/sh -c`. It must answer its health path. An image without `/bin/sh` and without
   an ENTRYPOINT fails here, not in production. The check caught a rebuilt copy of the image that
   caused the outage.
2. After pushing, read the manifest back (`docker buildx imagetools inspect --raw`). Its
   `mediaType` must be `application/vnd.docker.distribution.manifest.v2+json`. Its config digest
   is the image ID the release must name.
3. After releasing, check that the new release's description names that image ID; a refused
   push can still print `done`.
4. Check the live app; on failure, roll back to the release recorded before the push.

Base images get security fixes after you build. An image is only as patched as its last build,
so schedule rebuilds (and the checks above with them) rather than rebuilding only when the code
changes.

## 4. Record/replay for a behaviour-preserving port

**CASE-STUDY EVIDENCE.** The port was held to the original by recording 132 HTTP request and
response pairs from the running original and replaying them against the new build. On top of
that, the existing integration tests were pointed at the new binary through an environment
variable, and every generated download (zip, static site, MIME message) was diffed after
normalizing digests and dates.

Differences the replay found, which unit tests would probably have missed:

- **Header-name case.** hyper writes header names in lowercase. HTTP header names are
  case-insensitive, but a test that copied headers into a plain dict failed on `headers["Location"]`.
  `hyper::server::conn::http1::Builder::title_case_headers(true)` restores the usual capitals.
- **MIME line endings.** Python's `email` package writes CRLF inside base64-encoded text parts; a
  port that encodes LF changes the decoded content.
- **A JSON-RPC batch of one.** The original's SDK answered a one-message batch with a bare
  object, not an array. Byte-identical ports have to copy such quirks, or record a decision to change them.
- **Markdown renderer choice.** Against markdown-it-py's output on 657 documents (the CommonMark
  spec examples plus project posts), `markdown-it` 0.6.1 (Rust) matched 654 and `comrak` matched 597.
  The three misses were empty blockquotes, `<blockquote>\n</blockquote>` against
  `<blockquote></blockquote>`. When the goal is identical output, measure renderer agreement
  before you choose one.

Keep the replay suite after the port. It is the regression test for the next change.

## 5. Benchmark both builds under the same conditions

- Alternate the builds (A, B, B, A) on the same machine, and report the machine's load.
  Background containers moved single runs by 2×.
- Count only the service's own processes for memory and CPU; leave the database and the load
  generator out.
- Give both builds the same external costs (§1). A difference hidden by a shared bottleneck is
  invisible, not absent.

Results for this port (mean of two alternating rounds, 8 clients): 3–28× the throughput,
8–35× less CPU per request, idle memory 121 MB → 9 MB, container image 438 MB → 56.5 MB. On the
dyno, memory went from about 96 MB to 10.8 MB.
