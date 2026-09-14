# Delegated wait and emergency stop

Проверено: 2026-09-08. Authorized platform repair after WHOCPA intake incident.

Consumer: normal project coordinator `project_delegate` and the HTTP/signal
emergency-stop service. WHOCPA remains paused; live proof uses an isolated fixture.

1. Lifecycle owner: recognize the real project delegation receipt, preserve the
   current durable task only while fresh registry evidence shows owned work active;
   require acceptance checks and closure after the children finish.
2. Stop owner: stop the host process for a dedicated host-backed session even when
   the session relay fails. Do not kill a shared runner outside the requested scope.
   Unconfirmed delivery must produce an incomplete, retryable stop.
3. Store owner: after confirmed session stop, atomically abandon its running tasks
   with `emergency_stop`; preserve other sessions and all terminal tasks, and refuse
   a changed runner binding. Never turn a cancellation into success or failure.
4. Independent exact-diff review, focused regression tests and static checks, then
   exclusive idle merge/build/install and harmless installed-runtime verification.

Evidence: regression first fails on fca848df; passes after the bounded fixes.
Verify delegated wait and later completion, refused/unavailable stop, isolated
subtree boundaries, store failure/retry, and actual runner exit in the installed app.
