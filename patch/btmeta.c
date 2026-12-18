/* Bluetooth track information (docs/internals.md#bluetooth-track-information): the record q2mpris
 * (patch/mpris.c) sends to bluetoothd. The UI loop polls at most four times a second with
 * Bluetooth on, plus an immediate poll on track, link or privacy changes. It reads the same fields
 * as stock's send: the play status, g_play_id3_info's tags (the file's name for
 * an empty title), the queue place and the play time. A change, or a position away from the one
 * expected (a seek), writes the record whole. Between records q2mpris runs the clock on from the
 * record's CLOCK_MONOTONIC stamp.
 *
 * Both AVRCP paths read the same BlueZ player. Apply Hide Track Info to the record before
 * q2mpris sees it. Only the UI thread reads the player and writes the record. */
#include "navigation.h"

#define RECORD "/tmp/q2-bt/nowplaying" /* S90play makes the folder (tools/build.py BOOT_HOOK) */
#define ID3_GENRE 0x604
#define SEEK_S 3 /* a position this far from the one expected is a seek */
#define FIELD 200

static struct {
    unsigned last_track, last_at, last_count, changed_at;
    int changed, observed, last_total, published_total, previous_total, previous_published,
        settling;
    unsigned key, at; /* fnv of the last record without its position, 0 none; when it went */
    int sec, playing; /* the position it gave, and whether it was playing */
    unsigned seek_track, seek_at, seek_count; /* track key at a seek, 0 none */
    int seek_to, seek_pending, seek_paused, seek_from, seek_reset, resuming;
    unsigned resumed_at;
    char device[16]; /* the last device's hide_key, "" to read its setting again */
    int visible;     /* the last published record contains real tags */
    int hide;        /* that device's Hide Track Info for the record */
} bm;

/* Q2POD BTH and the connected device's address (as its volume's BTV), "" with none. */
static void hide_key(char *key) {
    headset_volume_key(key);
    if (*key) key[2] = 'H';
}
static int hide_on(const char *key) { return config_value("Q2POD", key, 2, 0); }

/* Both the track-start and link callbacks can run off the UI thread. Coalesce their
 * requests and let the next UI pass bypass the 250 ms throttle. */
static int refresh;
void btmeta_refresh(void) {
    __atomic_store_n(&refresh, 1, __ATOMIC_RELEASE);
    loop_wake();
}

/* Serialize the final rename with entry to a link change. Never hold the lock across
 * a stock callback, a player read, a wake or a flush. Link callbacks can overlap. */
static int publish_lock[6]; /* zero-initialized MIPS glibc mutex */
static int changing;
void btmeta_link(int entering) {
    pthread_mutex_lock(publish_lock);
    changing += entering ? 1 : -1;
    __atomic_store_n(&refresh, 1, __ATOMIC_RELEASE);
    pthread_mutex_unlock(publish_lock);
    if (!entering) loop_wake();
}

/* Hide until the receiver is unambiguous. */
static void hide_sync(void) {
    char key[16];
    if (!headset_metadata_key(key)) {
        bm.hide = 1;
        *bm.device = 0;
        return;
    }
    if (!strcmp(key, bm.device)) return;
    bm.hide = hide_on(key);
    memcpy(bm.device, key, sizeof key);
}

/* Withdraw the old public record without needing space for a new one. q2mpris
 * watches for removal too. Force a fresh publish even if the setting fails to save. */
static int withdraw_visible(void) {
    if (!bm.visible) return 1;
    if (unlink(RECORD) && *__errno_location() != 2) return 0; /* ENOENT */
    bm.visible = 0;
    bm.key = 0;
    return 1;
}

static void hide_text(void *label, int on) { list_toggle(label, tr("Hide Track Info"), on); }
static int hide_click(void *label, event_t *event) {
    char key[16];
    hide_key(key);
    if (!*key) return 0; /* gone since the row was built */
    int on = !hide_on(key);
    if ((on && !withdraw_visible()) || write_int_config(on, "Q2POD", key)) {
        toast(tr("Could not save setting"));
        return 0;
    }
    *bm.device = 0;
    __atomic_store_n(&refresh, 1, __ATOMIC_RELEASE);
    hide_text(label, on);
    return 0;
}
/* settings.c ringnav_btrows, with a device the Q2 plays to connected: 78 high, as stock's rows. */
void btmeta_row(widget_t *view) {
    char key[16];
    hide_key(key);
    if (!*key) return;
    widget_t *label = list_row(view, 0, 0, 0), *button = P(label, W_PARENT),
             *item = P(button, W_PARENT);
    hide_text(label, hide_on(key));
    widget_on(button, EVT_CLICK, hide_click, label);
    widget_resize(item, I(item, W_W), 78);
    widget_restack(item, 8);
}

/* Separate CUE ranges can occupy the same queue slot and share a file.
 * listen_key includes the path and CUE start. Bind a paused seek to the same range. */
static unsigned bm_track(void *r) {
    if (!r) return 0;
    unsigned slot[] = { (unsigned)I(r, REC_CUE_END) };
    unsigned key = hash_bytes(listen_key(r), (const unsigned char *)slot, sizeof slot);
    return key | !key;
}

/* Stock reports the old position until Play: a seek while paused gives its target until then, or
 * until another track. */
void btmeta_seek(int target) {
    unsigned at, n;
    void *r = queue_now(&at, &n);
    bm.seek_track = bm_track(r);
    bm.seek_at = at;
    bm.seek_count = n;
    bm.seek_paused = mclGetPlayStatus() == 3;
    bm.resuming = 0;
    bm.seek_reset = bm.settling || !bm.observed || bm.seek_track != bm.last_track ||
                    (n == bm.last_count && at != bm.last_at);
    int total;
    if (bm.seek_paused && player_playtime_and_length(&bm.seek_from, &total) < 0) bm.seek_from = -1;
    bm.seek_to = target;
    bm.seek_pending = 1;
}

/* A tag as one line: control characters become spaces, and a cut falls on a UTF-8 character
 * boundary (a continuation byte is 10xxxxxx), so q2mpris never gets a torn character. */
static void bm_field(char *out, const char *in) {
    unsigned n = 0;
    for (; in[n] && n < FIELD - 1; n++) out[n] = (unsigned char)in[n] < 32 ? ' ' : in[n];
    if (in[n]) /* cut: back over any continuation bytes to the start of the torn character */
        while (n && ((unsigned char)in[n] & 0xc0) == 0x80) n--;
    out[n] = 0;
}

/* Each UI pass (playback_poll). */
void btmeta_poll(void) {
    static unsigned next;
    if (!(g_bluetoothflag || bt_linkstatus)) {
        /* A new BlueZ owner registers from disk before the next connection poll.
         * Replace public tags once. On failure withdraw them instead. */
        static char off[] = "status=Stopped\ntitle=Q2 Pod\n";
        if (bm.visible) {
            if (blob_io(RECORD, RECORD ".tmp", off, sizeof off - 1, 1))
                bm.visible = 0;
            else
                withdraw_visible();
        }
        bm.key = 0;
        bm.observed = bm.settling = bm.last_total = bm.published_total = 0;
        bm.seek_pending = 0;
        /* Keep a paused seek across reconnect only while playback stays paused. */
        if (bm.seek_paused && mclGetPlayStatus() != 3) bm.seek_paused = 0;
        return;
    }
    unsigned t = time_now_ms(), at, n;
    if (!__atomic_exchange_n(&refresh, 0, __ATOMIC_ACQUIRE) && (int)(t - next) < 0) return;
    next = t + 250;
    int status = mclGetPlayStatus(); /* 1 stopped, 2 playing, 3 paused */
    const char *id3 = (const char *)g_play_id3_info, *name = 0;
    void *r = queue_now(&at, &n);
    if (r) name = P(r, REC_NAME);
    char title[FIELD], artist[FIELD], album[FIELD], genre[FIELD];
    bm_field(title, id3[ID3_TITLE] || !name ? id3 + ID3_TITLE : name);
    bm_field(artist, id3 + ID3_ARTIST);
    bm_field(album, id3 + ID3_ALBUM);
    bm_field(genre, id3 + ID3_GENRE);
    int sec = 0, total = 0;
    int valid = player_playtime_and_length(&sec, &total) >= 0;
    if (!valid || status == 1) sec = total = 0;
    hide_sync();
    if (__atomic_load_n(&refresh, __ATOMIC_ACQUIRE)) return;
    unsigned track = bm_track(r);
    /* A different slot in the same queue can hold a second copy of the song.
     * Removing preceding entries can move the same paused song to a new slot. */
    if (bm.seek_track &&
        (status == 1 || track != bm.seek_track || (bm.seek_count == n && bm.seek_at != at))) {
        bm.seek_track = 0;
        bm.seek_pending = bm.seek_paused = 0;
    }
    bm.seek_at = at;
    bm.seek_count = n;
    int skipped =
        bm.observed && (bm.last_track != track || (bm.last_count == n && bm.last_at != at));
    if (skipped) {
        bm.previous_total = bm.last_total;
        bm.previous_published = bm.published_total;
        bm.changed_at = t;
        bm.changed = bm.settling = 1;
    }
    int stale =
        bm.settling && (!total || total == bm.previous_total || total == bm.previous_published);
    /* Play can precede the clock update. Wait at most two seconds for it.
     * A changed clock also catches a Play/Pause between two samples. */
    if (bm.seek_paused) {
        if (status == 2 && !bm.resuming) {
            bm.resuming = 1;
            bm.resumed_at = t;
        }
        /* After a skip the first zero belongs to the new song, even if Play or
         * reconnect came first. A nonzero advance can be a Play/Pause between polls. */
        if (valid && bm.seek_reset && !sec) {
            bm.seek_from = 0;
            bm.seek_reset = 0;
        }
        if (valid && bm.seek_from < 0) bm.seek_from = sec;
        if ((valid && sec != bm.seek_from) || status == 1 ||
            (bm.resuming && t - bm.resumed_at >= 2000))
            bm.seek_paused = 0;
    }
    if (bm.seek_pending || bm.seek_paused) sec = bm.seek_to;
    /* On a skip the queue and tags can move before the player clock. Never pair a new
     * title with the preceding track's running clock while the two are settling. A
     * seek or a fresh duration wins immediately. Equal-length songs time out. */
    /* Observe each song even when a record is unchanged or its rename fails.
     * Keep the preceding duration fixed while retrying this song. */
    bm.observed = 1;
    bm.last_track = track;
    bm.last_count = n;
    bm.last_at = at;
    int hold = stale && (!bm.seek_pending || bm.seek_paused) && t - bm.changed_at < 1500;
    if (hold) {
        total = 0;
        if (!bm.seek_paused) sec = 0;
    } else if (total > 0)
        bm.last_total = total;
    int duration = total;
    unsigned place = playback_place(at) + 1;
    if (bm.hide) {
        memcpy(title, "Q2 Pod", sizeof "Q2 Pod");
        *artist = *album = *genre = 0;
        total = 0;
        place = 0;
    }
    char text[2048]; /* mpris.c RECORD_MAX: four fields and the numbers fit with room to spare */
    int k =
        tk_snprintf(text, sizeof text,
                    "status=%s\ntitle=%s\nartist=%s\nalbum=%s\ngenre=%s\nduration=%d\ntrack=%u\n",
                    status == 2   ? "Playing"
                    : status == 3 ? "Paused"
                                  : "Stopped",
                    title, artist, album, genre, total * 1000, place);
    unsigned key = fnv(FNV_SEED, (const unsigned char *)text);
    int expected = bm.sec + (bm.playing ? (int)((t - bm.at) / 1000) : 0);
    /* Publish the first unmasked time even within the usual seek tolerance. */
    if (!(bm.hide && bm.changed) && hold == bm.settling && key == bm.key &&
        sec <= expected + SEEK_S && sec + SEEK_S >= expected && !bm.seek_pending)
        return;
    tk_snprintf(text + k, sizeof text - (unsigned)k, "position=%d\nnow=%u\n", sec * 1000,
                (unsigned)now_ms());
    /* A receiver can change during flush or close. Only rename a current snapshot. */
    if (!blob_io(0, RECORD ".tmp", text, strlen(text), 1)) {
        if (bm.hide) withdraw_visible();
        return;
    }
    pthread_mutex_lock(publish_lock);
    int saved =
        !changing && !__atomic_load_n(&refresh, __ATOMIC_ACQUIRE) && !rename(RECORD ".tmp", RECORD);
    pthread_mutex_unlock(publish_lock);
    if (!saved) {
        unlink(RECORD ".tmp");
        if (bm.hide) withdraw_visible();
        return;
    }
    bm.changed = 0;
    if (duration) bm.published_total = duration;
    bm.visible = !bm.hide;
    bm.key = key;
    bm.settling = hold;
    bm.seek_pending = 0;
    bm.sec = sec;
    bm.at = t;
    bm.playing = status == 2;
}
