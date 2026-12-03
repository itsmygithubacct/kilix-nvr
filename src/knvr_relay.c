#include "knvr_relay.h"

#include <errno.h>
#include <poll.h>
#include <stdio.h>
#include <string.h>
#include <sys/socket.h>
#include <sys/wait.h>
#include <unistd.h>

/* One packet per path during setup, then one per thumbnail. EOF tells the
 * helper to reap its children even if the recorder was killed. */
bool knvr_relay_open(knvr_relay *relay, const char *settings)
{
    int pair[2];
    if (socketpair(AF_UNIX, SOCK_SEQPACKET | SOCK_CLOEXEC, 0, pair) < 0)
        return false;
    relay->pid = fork();
    if (relay->pid == 0) {
        close(pair[0]);
        if (setpgid(0, 0) < 0 || dup2(pair[1], STDIN_FILENO) < 0) _exit(1);
        close(pair[1]);
        execl("/proc/self/exe", "kilix-nvr", "relay-worker", settings,
              (char *)NULL);
        _exit(1);
    }
    close(pair[1]);
    relay->fd = pair[0];
    return relay->pid > 0;
}

bool knvr_relay_path(knvr_relay *relay, const char *path, const char *source)
{
    char escaped[KRTSP_URL_MAX * 3];
    char message[sizeof(escaped) + KRTSP_NAME_MAX + 8];
    if (!krtsp_url_escape_password(source, escaped, sizeof(escaped)))
        return false;
    int n = snprintf(message, sizeof(message), "%s\n%s", path, escaped);
    return n > 0 && (size_t)n < sizeof(message) &&
           send(relay->fd, message, (size_t)n, MSG_NOSIGNAL) == n;
}

bool knvr_relay_ready(knvr_relay *relay)
{
    struct pollfd p = {relay->fd, POLLIN, 0};
    if (send(relay->fd, ".", 1, MSG_NOSIGNAL) != 1 ||
        poll(&p, 1, 10000) <= 0) return false;
    char response[sizeof(relay->base) + 1];
    ssize_t n = recv(relay->fd, response, sizeof(response) - 1, 0);
    if (n <= 1 || n == (ssize_t)sizeof(response) - 1) return false;
    response[n] = 0;
    relay->birdseye = response[0] == '1';
    if (strncmp(response + 1, "rtsp://", 7) != 0) return false;
    strcpy(relay->base, response + 1);
    return true;
}

bool knvr_relay_alive(knvr_relay *relay)
{
    if (relay->pid <= 0) return true;
    int status;
    pid_t ended = waitpid(relay->pid, &status, WNOHANG);
    if (ended == 0 || (ended < 0 && errno == EINTR)) return true;
    /* Also retire the listener if its Python supervisor died abruptly. */
    if (ended > 0 && WIFSIGNALED(status)) (void)kill(-ended, SIGTERM);
    relay->pid = 0;
    return false;
}

void knvr_relay_close(knvr_relay *relay)
{
    if (relay->fd >= 0) close(relay->fd);
    if (relay->pid > 0)
        while (waitpid(relay->pid, NULL, 0) < 0 && errno == EINTR) {}
    /* Closed is the same as never opened: alive, and safe to close again. */
    relay->fd = -1;
    relay->pid = 0;
}

void knvr_relay_frame(knvr_relay *relay, const char *name, const uint8_t *bgra,
                      int width, int height)
{
    enum { W = 256, H = 144 };
    unsigned char rgb[W * H * 3];
    for (int y = 0; y < H; y++) {
        for (int x = 0; x < W; x++) {
            const uint8_t *pixel = bgra + 4 * ((y * height / H) * width +
                                               x * width / W);
            size_t i = (size_t)(y * W + x) * 3u;
            rgb[i] = pixel[2];
            rgb[i + 1] = pixel[1];
            rgb[i + 2] = pixel[0];
        }
    }
    struct iovec parts[] = {{(void *)name, strlen(name) + 1}, {rgb, sizeof(rgb)}};
    struct msghdr msg = {.msg_iov = parts, .msg_iovlen = 2};
    /* Drop a preview if the encoder is behind. Archive and motion continue. */
    (void)sendmsg(relay->fd, &msg, MSG_DONTWAIT | MSG_NOSIGNAL);
}
