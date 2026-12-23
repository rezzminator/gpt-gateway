
from gpt_gateway import db, frames, upstream

# The product's own waits a test would run into only because the host is slow, lifted for the in-process gateway;
# jail.lift_limits does the same for a copy a child process runs. A test whose subject is one of them patches it.
db.WAIT_SECONDS = frames.SEND_SECONDS = upstream.CONNECT_SECONDS = upstream.REUSE_WINDOW_SECONDS = 3600
