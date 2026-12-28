/* Minimal standalone evdev key listener (fallback/diagnostic helper).
 *
 * Reads whole 16-byte struct input_event records from DEVICE and executes
 * COMMAND [ARGS...] via fork/execv (waiting for each child) whenever EV_KEY
 * with code KEY_CODE arrives with value == 1 (and also value == 0 when
 * HERMES_KEY_TRIGGER_RELEASE=1, for latching switches without autorepeat value 2).
 *
 * Production button handling lives in hermes-control-armhf --daemon. Never run
 * this listener in parallel with the daemon on the same input device/key.
 */
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

static int read_full(int fd, void *buffer, size_t length) {
    uint8_t *output = buffer;
    while (length) {
        ssize_t done = read(fd, output, length);
        if (done < 0 && errno == EINTR) continue;
        if (done <= 0) return -1;
        output += done;
        length -= (size_t)done;
    }
    return 0;
}

int main(int argc, char **argv) {
    if (argc < 4 || sizeof(struct input_event) != 16) {
        fprintf(stderr, "Usage: %s DEVICE KEY_CODE COMMAND [ARGS...] (16-byte input_event required)\n", argv[0]);
        return 2;
    }
    char *end = NULL;
    unsigned long wanted_long = strtoul(argv[2], &end, 0);
    if (!end || *end != '\0' || wanted_long > 0xffffUL) return 2;
    unsigned int wanted = (unsigned int)wanted_long;
    const char *release_setting = getenv("HERMES_KEY_TRIGGER_RELEASE");
    int trigger_release = release_setting && strcmp(release_setting, "1") == 0;
    int fd = open(argv[1], O_RDONLY);
    if (fd < 0) {
        fprintf(stderr, "open %s: %s\n", argv[1], strerror(errno));
        return 1;
    }
    printf("listening %s for EV_KEY %u -> %s\n", argv[1], wanted, argv[3]);
    fflush(stdout);
    for (;;) {
        struct input_event event;
        if (read_full(fd, &event, sizeof(event))) {
            fprintf(stderr, "read %s: %s\n", argv[1], strerror(errno));
            close(fd);
            return 1;
        }
        if (event.type != EV_KEY || event.code != wanted) continue;
        if (event.value != 1 && !(trigger_release && event.value == 0)) continue;
        printf("matched EV_KEY %u value=%d\n", wanted, event.value);
        fflush(stdout);
        pid_t child = fork();
        if (child == 0) {
            execv(argv[3], &argv[3]);
            fprintf(stderr, "exec %s: %s\n", argv[3], strerror(errno));
            _exit(1);
        }
        if (child > 0) {
            while (waitpid(child, NULL, 0) < 0 && errno == EINTR) {}
        }
    }
}
