/* Diagnostic evdev logger: polls /dev/input/event0..event4 and prints EV_* events.
 * Uses unbuffered line output (fflush after each line) so piping into other
 * tools never hides key events due to block buffering. ARM 32-bit layout
 * (16-byte struct input_event) is required.
 */
#include <errno.h>
#include <fcntl.h>
#include <linux/input.h>
#include <poll.h>
#include <stdint.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

int main(void) {
    if (sizeof(struct input_event) != 16) {
        fprintf(stderr, "16-byte input_event required (run on ARM 32-bit speaker)\n");
        return 2;
    }
    struct pollfd fds[5];
    int numbers[5];
    int count = 0;
    for (int number = 0; number <= 4; ++number) {
        char path[64];
        snprintf(path, sizeof(path), "/dev/input/event%d", number);
        int fd = open(path, O_RDONLY | O_NONBLOCK);
        if (fd < 0) {
            printf("open %s failed: %s\n", path, strerror(errno));
            fflush(stdout);
            continue;
        }
        fds[count].fd = fd;
        fds[count].events = POLLIN;
        numbers[count] = number;
        ++count;
        printf("listening %s\n", path);
        fflush(stdout);
    }
    while (count > 0) {
        if (poll(fds, (nfds_t)count, -1) < 0) {
            if (errno == EINTR) continue;
            return 1;
        }
        for (int index = 0; index < count; ++index) {
            if (!(fds[index].revents & POLLIN)) continue;
            struct input_event event;
            ssize_t done = 0;
            while ((done = read(fds[index].fd, &event, sizeof(event))) == (ssize_t)sizeof(event)) {
                printf("event%d type=%u code=%u value=%d sec=%u usec=%u\n",
                       numbers[index], event.type, event.code, event.value,
                       (unsigned int)event.input_event_sec,
                       (unsigned int)event.input_event_usec);
                fflush(stdout);
            }
            if (done < 0 && errno != EAGAIN && errno != EWOULDBLOCK) {
                printf("event%d read error: %s\n", numbers[index], strerror(errno));
                fflush(stdout);
            }
        }
    }
    return 0;
}
