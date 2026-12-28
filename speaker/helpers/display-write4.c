/* Write four digits through the stock /dev/isl32360 character device ioctls.
 *
 * Performs the same four ioctls as the stock clock function, passing a pointer
 * to the same 4-byte buffer to each in descending command order:
 *   0x40075315, 0x40075314, 0x40075313, 0x40075312
 * Buffer byte order: minute ones, minute tens, hour ones, hour tens.
 * Example: "4 3 2 1" displays 12:34 (with clock format/colon controlled by stock).
 */
#include <errno.h>
#include <fcntl.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>
#include <sys/ioctl.h>

int main(int argc, char **argv) {
    if (argc != 5) {
        fprintf(stderr, "Usage: %s MINUTE_ONES MINUTE_TENS HOUR_ONES HOUR_TENS\n", argv[0]);
        return 2;
    }
    uint8_t digits[4];
    for (int index = 0; index < 4; ++index) {
        char *end = NULL;
        unsigned long value = strtoul(argv[index + 1], &end, 0);
        if (!end || *end != '\0' || value > 255) return 2;
        digits[index] = (uint8_t)value;
    }
    int fd = open("/dev/isl32360", O_RDWR | O_NONBLOCK);
    if (fd < 0) {
        fprintf(stderr, "open /dev/isl32360: %s\n", strerror(errno));
        return 1;
    }
    const unsigned long commands[4] = {0x40075315UL, 0x40075314UL, 0x40075313UL, 0x40075312UL};
    for (int index = 0; index < 4; ++index) {
        if (ioctl(fd, commands[index], digits) < 0) {
            fprintf(stderr, "ioctl 0x%08lx: %s\n", commands[index], strerror(errno));
            close(fd);
            return 1;
        }
    }
    printf("stock digit sequence: %02x %02x %02x %02x\n", digits[0], digits[1], digits[2], digits[3]);
    close(fd);
    return 0;
}
