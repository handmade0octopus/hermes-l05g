/* Inert replacement for non-oneshot Android init services (mute_service, input_service).
 *
 * Android init restarts non-oneshot "class service" processes that exit, so an
 * exiting stub would be respawned forever. This stub opens no devices, uses 0%
 * CPU in pause(), and ignores SIGTERM so the service stays in a clean "running"
 * state without ever executing the stock binary. SIGKILL (used by init's stop
 * escalation) and unmounting the bind mount still terminate/unmask it cleanly.
 */
#include <signal.h>
#include <unistd.h>

int main(void) {
    signal(SIGTERM, SIG_IGN);
    signal(SIGHUP, SIG_IGN);
    signal(SIGINT, SIG_IGN);
    for (;;) {
        pause();
    }
    return 0;
}
