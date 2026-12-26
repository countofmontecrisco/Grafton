#include <unistd.h>
// Verify the reverse endpoint of this live connection in the managed service.
// A listening socket or another accepted connection on the same port is insufficient.
#include <arpa/inet.h>
#include <libproc.h>
#include <netinet/in.h>
#include <sys/socket.h>

int peer_matches(pid_t pid, int fd, int port) {
    struct sockaddr_in local, remote;
    socklen_t len = sizeof local;
    const uint32_t loopback = htonl(INADDR_LOOPBACK);
    if (getsockname(fd, (struct sockaddr *)&local, &len) || len != sizeof local ||
        getpeername(fd, (struct sockaddr *)&remote, &len) || len != sizeof remote ||
        local.sin_family != AF_INET || remote.sin_family != AF_INET ||
        remote.sin_addr.s_addr != loopback || local.sin_addr.s_addr != loopback ||
        remote.sin_port != htons(port))
        return 0;

    // connect can finish before accept. Bound both delay and descriptor storage.
    struct proc_fdinfo files[4096];
    for (int attempt = 0; attempt < 7; ++attempt) {
        if (attempt)
            usleep(1000U << (attempt - 1));
        int bytes = proc_pidinfo(pid, PROC_PIDLISTFDS, 0, files, sizeof files);
        if (bytes <= 0)
            break;
        for (int i = bytes / (int)sizeof files[0] - 1; i >= 0; --i) {
            if (files[i].proc_fdtype != PROX_FDTYPE_SOCKET)
                continue;
            struct socket_fdinfo info;
            if (proc_pidfdinfo(pid, files[i].proc_fd, PROC_PIDFDSOCKETINFO, &info,
                               sizeof info) != sizeof info)
                continue;
            const struct tcp_sockinfo *tcp = &info.psi.soi_proto.pri_tcp;
            const struct in_sockinfo *ip = &tcp->tcpsi_ini;
            if (info.psi.soi_family == AF_INET && info.psi.soi_kind == SOCKINFO_TCP &&
                tcp->tcpsi_state == TSI_S_ESTABLISHED && ip->insi_lport == remote.sin_port &&
                ip->insi_fport == local.sin_port &&
                ip->insi_laddr.ina_46.i46a_addr4.s_addr == loopback &&
                ip->insi_faddr.ina_46.i46a_addr4.s_addr == loopback) {
                return 1;
            }
        }
    }
    return 0;
}
