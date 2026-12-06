# Dragonsuite reliability
- Drive Archaeology uses a read-only /health identity. A foreign listener is reported as a port conflict, cannot be started/stopped from the Dashboard, and is never cleared by the standalone launcher. Other cards without a probe still report TCP reachability; always-on is a scheduling label.
- The overnight monitor defers a locked run within its local window and reports missed, unfinished, or unsuccessful runs separately. Completion is recorded after the report is written.
- A push failure keeps local commits and adds a nightly attention item. Review queued changes and remote destinations before restoring authentication; the next scheduled run can push them.
- Inspect the Dashboard service cgroup before restarting it. Longer term, give launched tools independent service scopes.
- Pilot one older tool at a time: verify identity on launch, verify an actual test artifact and the configured output path, stop by registered process, and check VRAM returned to baseline. Document intentional exceptions instead of forcing identical launch scripts.
