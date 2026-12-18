/* V1.39 bluetoothd target. The GLib loop owns one source per
 * controller, from RegisterNotification until CHANGED or disconnect. */
typedef unsigned char byte;
typedef unsigned word;
typedef int (*handler)(byte *, byte *, word);
typedef int (*send_fn)(void *, word, word, word, byte *, word);
typedef word (*add_fn)(word, int (*)(byte *), byte *);
typedef int (*remove_fn)(word);

struct position {
    byte event, status, reset, end; /* event: 1 pending, 2 retry, 3 retry advanced by an event */
    word timer, base, interval, start, length;
};

static inline __attribute__((always_inline)) word load(const byte *p) {
    return (word)p[0] << 24 | (word)p[1] << 16 | (word)p[2] << 8 | p[3];
}

static inline __attribute__((always_inline)) void store(byte *p, word v) {
    p[0] = v >> 24;
    p[1] = (byte)(v >> 16);
    p[2] = (byte)(v >> 8);
    p[3] = (byte)(v);
}

/* Ask the same live player as GetPlayStatus. Stock reports zero without a player. */
static inline __attribute__((always_inline)) word current(word base, byte *session, word *length,
                                                          byte *status) {
    byte reply[16];
    reply[5] = reply[6] = 0;
    byte **target = *(byte ***)(session + 12);
    if (!target || !*target || ((handler)(base + 0x37324))(session, reply, 0) != 12) {
        *length = ~0u;
        *status = 0;
        return ~0u;
    }
    *length = load(reply + 7);
    *status = reply[15];
    return load(reply + 11);
}

/* Re-arm a single GLib source. A player event interrupts a distant deadline.
 * Defer the read until the stock dispatch has finished updating the player. */
static inline __attribute__((always_inline)) void arm(struct position *p, byte *session, word ms) {
    if (p->timer) (*(remove_fn *)(p->base + 0x137604))(p->timer);
    p->timer =
        (*(add_fn *)(p->base + 0x13749c))(ms, (int (*)(byte *))(p->base + 0x14e920), session);
}

static inline __attribute__((always_inline)) word deadline(word now, word length, word remaining,
                                                           byte status) {
    /* No elapsed-time deadline while stopped or paused. Stock reports changes via dispatch.
     * Keep a sparse backstop for silent changes to player availability or duration. */
    if (status != 1 || now == ~0u) return 60000;
    if (length != ~0u && length > now && length - now < remaining) remaining = length - now;
    return remaining < 200 ? 200 : remaining > 60000 ? 60000 : remaining;
}

__attribute__((section(".change"))) void change(byte *session, word event) {
    struct position *p = (void *)(session + 0x44);
    if (!(session[0x2e] & 32) || event > 5 || !event) return;
    /* Advance a retry once per burst. Keep the backoff if this send also fails. */
    if (p->event == 2) {
        p->event = 3;
        arm(p, session, 50);
    } else if (!p->event && !p->reset && !p->end)
        arm(p, session, 50);
    if (event == 5)
        p->reset = 1;
    else if (event == 3)
        p->end = 1;
    else if (!p->event)
        p->event = 1;
}

/* Replaces the disconnect call to the continuation cleanup. Its argument
 * points to the final field of the original 0x44-byte session. */
__attribute__((section(".disconnect"))) int disconnect(byte *pending) {
    word entry;
    __asm__ volatile("move %0, $25" : "=r"(entry));
    word base = entry - 0x14e420;
    struct position *p = (void *)(pending + 4);
    if (p->timer) {
        (*(remove_fn *)(base + 0x137604))(p->timer);
        p->timer = 0;
    }
    return ((int (*)(byte *))(base + 0x39350))(pending);
}

__attribute__((section(".subscribe"))) int subscribe(byte *session, byte *packet, word label) {
    word entry;
    __asm__ volatile("move %0, $25" : "=r"(entry));
    word base = entry - 0x14e520;
    if (packet[5] || packet[6] != 5 || packet[7] != 5 || !(session[0x2c] & 32))
        return ((handler)(base + 0x38c14))(session, packet, label);

    struct position *p = (void *)(session + 0x44);
    word seconds = load(packet + 8);
    if (!seconds) {
        packet[6] = packet[7] = 1; /* invalid parameter */
        return 10;
    }
    /* Re-registration replaces the saved label and baseline, never adds a second source. */
    p->base = base;
    p->start = current(base, session, &p->length, &p->status);
    p->event = p->reset = p->end = 0;
    p->interval = seconds > ~0u / 1000 ? ~0u : seconds * 1000;
    arm(p, session, deadline(p->start, p->length, p->interval, p->status));
    if (!p->timer) {
        packet[6] = 1;
        packet[7] = 3; /* internal error */
        return 10;
    }
    /* Stock clears this bit and rejects the original label on addressed-player reset. */
    session[0x36] = (byte)label;
    session[0x2e] |= 32;
    store(packet + 8, p->start);
    return 15; /* interim */
}

__attribute__((section(".tick"))) int tick(byte *session) {
    struct position *p = (void *)(session + 0x44);
    if (!(session[0x2e] & 32)) {
        p->timer = 0;
        return 0;
    }
    p->timer = 0; /* retire this source on every return */
    send_fn send = (send_fn)(p->base + 0x351f0);
    /* On a failed addressed-player reset the stock loop leaves the bit set.
     * Retry its rejection without consulting the replacement player. */
    if (p->reset) {
        byte rejected[8];
        store(rejected, 0x00195831);
        store(rejected + 4, 0x00000116);
        if (send(*(void **)(session + 4), session[0x36], 10, 9, rejected, 8) < 0) goto retry;
        goto done;
    }
    word length;
    byte status;
    word now = current(p->base, session, &length, &status);
    word distance = now > p->start ? now - p->start : p->start - now;
    /* Stock routes a Position write through end when duration is unknown.
     * The write can be a seek even though there is no known boundary. */
    int boundary = (p->end && (!length || length == ~0u) && distance) ||
                   (now != p->start && (!now || now == ~0u || p->start == ~0u)) ||
                   (p->start < length && length != ~0u && (p->end || now >= length));
    if (!boundary && status == p->status && length == p->length && !p->event &&
        distance < p->interval) {
        p->end = 0;
        arm(p, session, deadline(now, length, p->interval - distance, status));
        return 0;
    }

    byte response[12];
    store(response, 0x00195831);
    store(response + 4, 0x00000505);
    store(response + 8, now);
    if (send(*(void **)(session + 4), session[0x36], 13, 9, response, sizeof response) < 0)
        goto retry;
done:
    session[0x2e] &= (byte)~32u;
    p->timer = 0;
    return 0;
retry:
    /* Retry promptly once, then back off until delivery or disconnect. */
    arm(p, session, p->event >= 2 ? 5000 : 200);
    p->event = 2;
    return 0;
}
