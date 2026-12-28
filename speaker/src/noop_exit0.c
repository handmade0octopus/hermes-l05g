/* Inert replacement for oneshot Android init services (iot_audio, cast_receiver).
 *
 * Exits immediately with status 0 so init marks the oneshot service "stopped"
 * permanently and never respawns it or its child daemons.
 */
int main(void) {
    return 0;
}
