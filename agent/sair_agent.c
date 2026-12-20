/*
 * sair_agent - minimal outbound-only control agent for sair_main.
 * Static ARM build; no shell, no dynamic libraries beyond musl libc.
 * Protocol: HMAC-SHA256 signed HTTP long-poll on existing media port.
 */
#include <arpa/inet.h>
#include <ctype.h>
#include <dirent.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <signal.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/select.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/time.h>
#include <unistd.h>

#define MAX_LINE 512
#define MAX_BODY 1024
#define MAX_URL 512
#define LOG_LIMIT 32768

/* ---------------- SHA-256 ---------------- */
typedef struct {
    uint32_t h[8];
    uint64_t len;
    uint8_t buf[64];
    size_t buflen;
} sha256_ctx;

static const uint32_t K256[64] = {
    0x428a2f98u,0x71374491u,0xb5c0fbcfu,0xe9b5dba5u,0x3956c25bu,0x59f111f1u,0x923f82a4u,0xab1c5ed5u,
    0xd807aa98u,0x12835b01u,0x243185beu,0x550c7dc3u,0x72be5d74u,0x80deb1feu,0x9bdc06a7u,0xc19bf174u,
    0xe49b69c1u,0xefbe4786u,0x0fc19dc6u,0x240ca1ccu,0x2de92c6fu,0x4a7484aau,0x5cb0a9dcu,0x76f988dau,
    0x983e5152u,0xa831c66du,0xb00327c8u,0xbf597fc7u,0xc6e00bf3u,0xd5a79147u,0x06ca6351u,0x14292967u,
    0x27b70a85u,0x2e1b2138u,0x4d2c6dfcu,0x53380d13u,0x650a7354u,0x766a0abbu,0x81c2c92eu,0x92722c85u,
    0xa2bfe8a1u,0xa81a664bu,0xc24b8b70u,0xc76c51a3u,0xd192e819u,0xd6990624u,0xf40e3585u,0x106aa070u,
    0x19a4c116u,0x1e376c08u,0x2748774cu,0x34b0bcb5u,0x391c0cb3u,0x4ed8aa4au,0x5b9cca4fu,0x682e6ff3u,
    0x748f82eeu,0x78a5636fu,0x84c87814u,0x8cc70208u,0x90befffau,0xa4506cebu,0xbef9a3f7u,0xc67178f2u
};

static uint32_t rotr(uint32_t x, int n) { return (x >> n) | (x << (32 - n)); }

static void sha256_transform(sha256_ctx *c, const uint8_t *p) {
    uint32_t w[64], a, b, cc, d, e, f, g, h, t1, t2;
    int i;
    for (i = 0; i < 16; i++)
        w[i] = ((uint32_t)p[i*4] << 24) | ((uint32_t)p[i*4+1] << 16) |
               ((uint32_t)p[i*4+2] << 8) | (uint32_t)p[i*4+3];
    for (i = 16; i < 64; i++) {
        uint32_t s0 = rotr(w[i-15],7) ^ rotr(w[i-15],18) ^ (w[i-15] >> 3);
        uint32_t s1 = rotr(w[i-2],17) ^ rotr(w[i-2],19) ^ (w[i-2] >> 10);
        w[i] = w[i-16] + s0 + w[i-7] + s1;
    }
    a=c->h[0]; b=c->h[1]; cc=c->h[2]; d=c->h[3];
    e=c->h[4]; f=c->h[5]; g=c->h[6]; h=c->h[7];
    for (i = 0; i < 64; i++) {
        uint32_t S1 = rotr(e,6) ^ rotr(e,11) ^ rotr(e,25);
        uint32_t ch = (e & f) ^ ((~e) & g);
        t1 = h + S1 + ch + K256[i] + w[i];
        uint32_t S0 = rotr(a,2) ^ rotr(a,13) ^ rotr(a,22);
        uint32_t maj = (a & b) ^ (a & cc) ^ (b & cc);
        t2 = S0 + maj;
        h=g; g=f; f=e; e=d+t1; d=cc; cc=b; b=a; a=t1+t2;
    }
    c->h[0]+=a; c->h[1]+=b; c->h[2]+=cc; c->h[3]+=d;
    c->h[4]+=e; c->h[5]+=f; c->h[6]+=g; c->h[7]+=h;
}

static void sha256_init(sha256_ctx *c) {
    static const uint32_t init[8] = {
        0x6a09e667u,0xbb67ae85u,0x3c6ef372u,0xa54ff53au,
        0x510e527fu,0x9b05688cu,0x1f83d9abu,0x5be0cd19u
    };
    memcpy(c->h, init, sizeof(init));
    c->len = 0;
    c->buflen = 0;
}

static void sha256_update(sha256_ctx *c, const void *data, size_t n) {
    const uint8_t *p = (const uint8_t *)data;
    c->len += n;
    while (n) {
        size_t take = 64 - c->buflen;
        if (take > n) take = n;
        memcpy(c->buf + c->buflen, p, take);
        c->buflen += take;
        p += take;
        n -= take;
        if (c->buflen == 64) {
            sha256_transform(c, c->buf);
            c->buflen = 0;
        }
    }
}

static void sha256_final(sha256_ctx *c, uint8_t out[32]) {
    uint64_t bits = c->len * 8;
    uint8_t pad[72];
    size_t padlen = (c->buflen < 56) ? (56 - c->buflen) : (120 - c->buflen);
    memset(pad, 0, sizeof(pad));
    pad[0] = 0x80;
    sha256_update(c, pad, padlen);
    uint8_t tail[8];
    int i;
    for (i = 0; i < 8; i++) tail[i] = (uint8_t)(bits >> (56 - 8*i));
    sha256_update(c, tail, 8);
    for (i = 0; i < 8; i++) {
        out[i*4]   = (uint8_t)(c->h[i] >> 24);
        out[i*4+1] = (uint8_t)(c->h[i] >> 16);
        out[i*4+2] = (uint8_t)(c->h[i] >> 8);
        out[i*4+3] = (uint8_t)c->h[i];
    }
}

static void hmac_sha256(const uint8_t *key, size_t keylen,
                        const char *msg, size_t msglen, uint8_t out[32]) {
    uint8_t k[64], ipad[64], opad[64], inner[32];
    sha256_ctx c;
    size_t i;
    memset(k, 0, sizeof(k));
    if (keylen > 64) {
        sha256_ctx kc; sha256_init(&kc); sha256_update(&kc, key, keylen); sha256_final(&kc, k);
        keylen = 32;
    }
    memcpy(k, key, keylen);
    for (i = 0; i < 64; i++) { ipad[i] = k[i] ^ 0x36; opad[i] = k[i] ^ 0x5c; }
    sha256_init(&c); sha256_update(&c, ipad, 64); sha256_update(&c, msg, msglen); sha256_final(&c, inner);
    sha256_init(&c); sha256_update(&c, opad, 64); sha256_update(&c, inner, 32); sha256_final(&c, out);
}

static int ct_equal(const uint8_t *a, const uint8_t *b, size_t n) {
    uint8_t d = 0;
    size_t i;
    for (i = 0; i < n; i++) d |= (uint8_t)(a[i] ^ b[i]);
    return d == 0;
}

/* ---------------- helpers ---------------- */
static void bytes_to_hex(const uint8_t *in, size_t n, char *out) {
    static const char hex[] = "0123456789abcdef";
    size_t i;
    for (i = 0; i < n; i++) {
        out[i*2] = hex[in[i] >> 4];
        out[i*2+1] = hex[in[i] & 15];
    }
    out[n*2] = '\0';
}

static int hexval(char c) {
    if (c >= '0' && c <= '9') return c - '0';
    if (c >= 'a' && c <= 'f') return c - 'a' + 10;
    if (c >= 'A' && c <= 'F') return c - 'A' + 10;
    return -1;
}

static int hex_to_bytes(const char *hex, uint8_t *out, size_t n) {
    size_t i;
    for (i = 0; i < n; i++) {
        int hi = hexval(hex[i*2]), lo = hexval(hex[i*2+1]);
        if (hi < 0 || lo < 0) return -1;
        out[i] = (uint8_t)((hi << 4) | lo);
    }
    return 0;
}

static void logline(const char *msg) {
    struct stat st;
    if (stat("/tmp/sair_agent.log", &st) == 0 && st.st_size > LOG_LIMIT) {
        unlink("/tmp/sair_agent.log.1");
        rename("/tmp/sair_agent.log", "/tmp/sair_agent.log.1");
    }
    int fd = open("/tmp/sair_agent.log", O_WRONLY | O_CREAT | O_APPEND, 0600);
    if (fd < 0) return;
    if (write(fd, msg, strlen(msg)) < 0) { /* ignore */ }
    if (write(fd, "\n", 1) < 0) { /* ignore */ }
    close(fd);
}

static int write_all(int fd, const void *buf, size_t n) {
    const uint8_t *p = (const uint8_t *)buf;
    while (n) {
        ssize_t w = write(fd, p, n);
        if (w < 0) { if (errno == EINTR) continue; return -1; }
        if (w == 0) return -1;
        p += w; n -= (size_t)w;
    }
    return 0;
}

static int atomic_write_json(const char *json) {
    const char *tmp = "/tmp/sair_cmd.json.tmp";
    const char *dst = "/tmp/sair_cmd.json";
    int fd = open(tmp, O_WRONLY | O_CREAT | O_TRUNC, 0600);
    if (fd < 0) return -1;
    if (write_all(fd, json, strlen(json)) != 0) { close(fd); unlink(tmp); return -1; }
    fsync(fd);
    close(fd);
    if (rename(tmp, dst) != 0) { unlink(tmp); return -1; }
    return 0;
}

static pid_t find_sair_pid(void) {
    DIR *d = opendir("/proc");
    if (!d) return 0;
    struct dirent *e;
    while ((e = readdir(d)) != NULL) {
        const char *n = e->d_name;
        size_t i;
        int numeric = 1;
        for (i = 0; n[i]; i++) if (!isdigit((unsigned char)n[i])) { numeric = 0; break; }
        if (!numeric || n[0] == '0') continue;
        char path[64];
        snprintf(path, sizeof(path), "/proc/%s/comm", n);
        int fd = open(path, O_RDONLY);
        if (fd < 0) continue;
        char comm[32];
        ssize_t r = read(fd, comm, sizeof(comm) - 1);
        close(fd);
        if (r <= 0) continue;
        comm[r] = '\0';
        if (strncmp(comm, "sair_main", 9) == 0) {
            pid_t pid = (pid_t)strtol(n, NULL, 10);
            closedir(d);
            return pid > 1 ? pid : 0;
        }
    }
    closedir(d);
    return 0;
}

static int signal_sair(void) {
    pid_t pid = find_sair_pid();
    if (pid <= 1) { logline("sair_main pid not found"); return -1; }
    if (kill(pid, SIGUSR1) != 0) { logline("kill failed"); return -1; }
    return 0;
}

static int valid_play_url(const char *url, const char *host, int port) {
    char prefix[128];
    snprintf(prefix, sizeof(prefix), "live://http://%s:%d/s/", host, port);
    size_t plen = strlen(prefix);
    size_t ulen = strlen(url);
    if (strncmp(url, prefix, plen) != 0) return 0;
    const char *id = url + plen;
    size_t i;
    for (i = 0; i < 32; i++) {
        char c = id[i];
        if (!((c >= '0' && c <= '9') || (c >= 'a' && c <= 'f'))) return 0;
    }
    const char *tail = id + 32;
    return (strcmp(tail, ".mp3") == 0 || strcmp(tail, ".wav") == 0) ? 1 : 0;
}

/* ---------------- config ---------------- */
typedef struct {
    char host[64];
    int port;
    char path[128];
    char keyfile[192];
} config_t;

static void trim(char *s) {
    while (*s && isspace((unsigned char)*s)) s++;
    char *e = s + strlen(s);
    while (e > s && isspace((unsigned char)e[-1])) *--e = '\0';
}

static int load_config(const char *file, config_t *cfg) {
    cfg->host[0] = '\0';
    cfg->port = 18081;
    strcpy(cfg->path, "/agent/poll");
    strcpy(cfg->keyfile, "/var/upgrade/sair_agent.key");
    FILE *fp = fopen(file, "r");
    if (!fp) return -1;
    char line[MAX_LINE];
    while (fgets(line, sizeof(line), fp)) {
        char *eq = strchr(line, '=');
        if (!eq) continue;
        *eq = '\0';
        char *k = line, *v = eq + 1;
        trim(k); trim(v);
        if (strcmp(k, "host") == 0) snprintf(cfg->host, sizeof(cfg->host), "%s", v);
        else if (strcmp(k, "port") == 0) cfg->port = atoi(v);
        else if (strcmp(k, "path") == 0) snprintf(cfg->path, sizeof(cfg->path), "%s", v);
        else if (strcmp(k, "keyfile") == 0) snprintf(cfg->keyfile, sizeof(cfg->keyfile), "%s", v);
    }
    fclose(fp);
    return (cfg->host[0] != '\0' && cfg->port > 0 && cfg->port < 65536) ? 0 : -1;
}

static int load_key(const char *file, uint8_t key[32]) {
    FILE *fp = fopen(file, "r");
    if (!fp) return -1;
    char buf[160];
    size_t n = fread(buf, 1, sizeof(buf) - 1, fp);
    fclose(fp);
    buf[n] = '\0';
    char hex[65];
    size_t i, j = 0;
    for (i = 0; i < n && j < 64; i++) {
        if (isxdigit((unsigned char)buf[i])) hex[j++] = buf[i];
    }
    if (j != 64) return -1;
    hex[64] = '\0';
    return hex_to_bytes(hex, key, 32);
}

/* ---------------- HTTP poll ---------------- */
static int recv_all(int fd, char *buf, size_t cap, size_t *got) {
    size_t total = 0;
    while (total < cap - 1) {
        ssize_t r = recv(fd, buf + total, cap - 1 - total, 0);
        if (r < 0) { if (errno == EINTR) continue; return -1; }
        if (r == 0) break;
        total += (size_t)r;
    }
    buf[total] = '\0';
    *got = total;
    return 0;
}

static char *find_field(char *body, const char *name) {
    char key[32];
    snprintf(key, sizeof(key), "%s=", name);
    char *p = strstr(body, key);
    if (!p) return NULL;
    return p + strlen(key);
}

static int field_uint(const char *s, uint64_t *out) {
    char *end = NULL;
    unsigned long long v = strtoull(s, &end, 10);
    if (end == s) return -1;
    *out = (uint64_t)v;
    return 0;
}

static int do_poll(const config_t *cfg, const uint8_t key[32],
                   uint64_t last_id, uint64_t ack,
                   uint64_t *cmdid, char *cmd, char *url,
                   uint64_t *resp_ack) {
    uint8_t raw[16];
    char nonce[33];
    int fd = -1, result = 0;
    int rfd = open("/dev/urandom", O_RDONLY);
    if (rfd >= 0) {
        ssize_t r = read(rfd, raw, sizeof(raw));
        close(rfd);
        if (r != (ssize_t)sizeof(raw)) return 0;
    } else {
        return 0;
    }
    bytes_to_hex(raw, 16, nonce);

    char msg[256];
    snprintf(msg, sizeof(msg), "poll|v1|%s|%llu|%llu", nonce,
             (unsigned long long)last_id, (unsigned long long)ack);
    uint8_t sig[32];
    char sigh[65];
    hmac_sha256(key, 32, msg, strlen(msg), sig);
    bytes_to_hex(sig, 32, sigh);

    char body[256];
    int blen = snprintf(body, sizeof(body), "nonce=%s\nlast_id=%llu\nack=%llu\nsig=%s\n",
                        nonce, (unsigned long long)last_id, (unsigned long long)ack, sigh);
    if (blen <= 0 || (size_t)blen >= sizeof(body)) return 0;

    struct sockaddr_in addr;
    memset(&addr, 0, sizeof(addr));
    addr.sin_family = AF_INET;
    addr.sin_port = htons((uint16_t)cfg->port);
    if (inet_pton(AF_INET, cfg->host, &addr.sin_addr) != 1) return 0;

    fd = socket(AF_INET, SOCK_STREAM, 0);
    if (fd < 0) return 0;
    int flags = fcntl(fd, F_GETFL, 0);
    fcntl(fd, F_SETFL, flags | O_NONBLOCK);
    int rc = connect(fd, (struct sockaddr *)&addr, sizeof(addr));
    if (rc < 0 && errno == EINPROGRESS) {
        fd_set wset;
        struct timeval tv; tv.tv_sec = 5; tv.tv_usec = 0;
        FD_ZERO(&wset); FD_SET(fd, &wset);
        rc = select(fd + 1, NULL, &wset, NULL, &tv);
        if (rc > 0) {
            int err = 0; socklen_t el = sizeof(err);
            getsockopt(fd, SOL_SOCKET, SO_ERROR, &err, &el);
            if (err != 0) rc = -1;
        } else rc = -1;
    }
    if (rc < 0) { close(fd); return 0; }
    fcntl(fd, F_SETFL, flags);
    struct timeval tv; tv.tv_sec = 30; tv.tv_usec = 0;
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    char req[768];
    int rlen = snprintf(req, sizeof(req),
        "POST %s HTTP/1.1\r\nHost: %s:%d\r\nContent-Type: text/plain\r\nContent-Length: %d\r\nConnection: close\r\n\r\n%s",
        cfg->path, cfg->host, cfg->port, blen, body);
    if (rlen <= 0 || (size_t)rlen >= sizeof(req) || write_all(fd, req, (size_t)rlen) != 0) goto done;

    char resp[MAX_BODY + 512];
    size_t got = 0;
    if (recv_all(fd, resp, sizeof(resp), &got) != 0 || got == 0) goto done;
    char *sep = strstr(resp, "\r\n\r\n");
    if (!sep) goto done;
    char *body_start = sep + 4;
    if (strncmp(resp, "HTTP/1.1 200", 12) != 0 && strncmp(resp, "HTTP/1.0 200", 12) != 0) goto done;
    size_t body_len = got - (size_t)(body_start - resp);
    if (body_len == 0 || body_len >= MAX_BODY) goto done;
    char rb[MAX_BODY];
    memcpy(rb, body_start, body_len);
    rb[body_len] = '\0';

    char *pnonce = find_field(rb, "nonce");
    char *pcid   = find_field(rb, "cmdid");
    char *pcmd   = find_field(rb, "cmd");
    char *purl   = find_field(rb, "url");
    char *psig   = find_field(rb, "sig");
    if (!pnonce || !pcid || !pcmd || !psig || strncmp(pnonce, nonce, 32) != 0) goto done;
    char resp_nonce[33];
    snprintf(resp_nonce, sizeof(resp_nonce), "%.*s", 32, pnonce);

    char url_buf[MAX_URL] = "";
    if (purl) {
        size_t j = 0;
        while (*purl && *purl != '\n' && *purl != '\r' && j < sizeof(url_buf) - 1) url_buf[j++] = *purl++;
        url_buf[j] = '\0';
    }
    /* strip line endings before reconstructing the exact signed message */
    char cid_buf[32]; size_t ci = 0;
    while (pcid[ci] && pcid[ci] != '\n' && pcid[ci] != '\r' && ci < sizeof(cid_buf) - 1) { cid_buf[ci] = pcid[ci]; ci++; }
    cid_buf[ci] = '\0';
    char cmd_buf[16]; size_t c = 0;
    while (pcmd[c] && pcmd[c] != '\n' && pcmd[c] != '\r' && c < sizeof(cmd_buf) - 1) { cmd_buf[c] = pcmd[c]; c++; }
    cmd_buf[c] = '\0';
    char msg2[768];
    snprintf(msg2, sizeof(msg2), "resp|v1|%s|%s|%s|%s", resp_nonce, cid_buf, cmd_buf, url_buf);
    uint8_t want[32], got_sig[32];
    hmac_sha256(key, 32, msg2, strlen(msg2), want);
    if (hex_to_bytes(psig, got_sig, 32) != 0 || !ct_equal(want, got_sig, 32)) {
        logline("bad response signature");
        goto done;
    }
    if (field_uint(cid_buf, cmdid) != 0) goto done;
    snprintf(cmd, 16, "%s", cmd_buf);
    snprintf(url, MAX_URL, "%s", url_buf);
    *resp_ack = *cmdid;
    result = 1;

done:
    if (fd >= 0) close(fd);
    return result;
}

int main(int argc, char **argv) {
    const char *conf = (argc > 1) ? argv[1] : "/var/upgrade/sair_agent.conf";
    config_t cfg;
    uint8_t key[32];
    if (load_config(conf, &cfg) != 0) { logline("bad config"); return 1; }
    if (load_key(cfg.keyfile, key) != 0) { logline("bad key file"); return 1; }
    logline("agent started");

    uint64_t last_id = 0, ack = 0;
    int backoff = 1;
    for (;;) {
        uint64_t cmdid = 0, rack = 0;
        char cmd[16] = "none";
        char url[MAX_URL] = "";
        if (do_poll(&cfg, key, last_id, ack, &cmdid, cmd, url, &rack)) {
            backoff = 1;
            ack = rack;
            if (cmdid > last_id) {
                if (strcmp(cmd, "play") == 0) {
                    if (!valid_play_url(url, cfg.host, cfg.port)) {
                        logline("rejected play url");
                    } else {
                        char json[MAX_URL + 64];
                        snprintf(json, sizeof(json), "{\"cmd\":\"play_url\",\"url\":\"%s\"}", url);
                        if (atomic_write_json(json) == 0 && signal_sair() == 0) {
                            last_id = cmdid;
                            logline("play executed");
                        } else logline("play write failed");
                    }
                } else if (strcmp(cmd, "stop") == 0) {
                    if (atomic_write_json("{\"cmd\":\"stop_media\"}") == 0 && signal_sair() == 0) {
                        last_id = cmdid;
                        logline("stop executed");
                    } else logline("stop write failed");
                }
            }
        } else {
            logline("poll failed");
            sleep(backoff);
            if (backoff < 30) backoff *= 2;
        }
    }
}
