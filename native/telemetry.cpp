// Telemetry fault detector for Fleet Copilot.
//
// One state machine per tractor. The server feeds it GPS samples (speed in kph,
// receive time in seconds) and, on every tick, asks whether something happened.
// It knows nothing about plans or LLMs: the caller says whether the plan wants
// the tractor moving and whether the plan already treats it as broken.
//
// Events returned by ft_step:
//   0 nothing
//   1 stall      plan wants the tractor working, it moved before, now speed < stall_speed for stall_s
//   2 link_lost  plan wants the tractor working and no sample arrived for link_s
//   3 recovered  after a stall or link loss, speed > move_speed for recover_s
//
// The Python fallback in fleet/telemetry.py implements the same rules line by line;
// tests/test_telemetry.py runs both on the same traces and compares every event.

#include <vector>

namespace {

struct Params {
    double stall_speed;  // kph below which a working tractor counts as stopped
    double stall_s;      // how long it must stay stopped
    double link_s;       // silence that counts as a lost link
    double move_speed;   // kph above which the tractor counts as moving
    double recover_s;    // how long it must keep moving after a fault
};

struct Track {
    bool has_data = false;
    double last_seen = 0.0;
    double speed = 0.0;
    bool seen_moving = false;
    double slow_since = -1.0;
    double fast_since = -1.0;
    bool faulted = false;
    bool saw_broken = false;
};

struct Detector {
    Params p;
    std::vector<Track> tracks;

    Track& at(int i) {
        if (i >= static_cast<int>(tracks.size())) tracks.resize(i + 1);
        return tracks[i];
    }
};

}  // namespace

extern "C" {

void* ft_new(double stall_speed, double stall_s, double link_s, double move_speed, double recover_s) {
    Detector* d = new Detector();
    d->p = Params{stall_speed, stall_s, link_s, move_speed, recover_s};
    return d;
}

void ft_free(void* h) { delete static_cast<Detector*>(h); }

void ft_sample(void* h, int idx, double now, double speed) {
    if (!h || idx < 0) return;
    Track& t = static_cast<Detector*>(h)->at(idx);
    t.has_data = true;
    t.last_seen = now;
    t.speed = speed;
}

// Clears a tractor's state (used after a reset of the simulation).
void ft_forget(void* h, int idx) {
    if (!h || idx < 0) return;
    static_cast<Detector*>(h)->at(idx) = Track();
}

int ft_step(void* h, int idx, double now, int want_work, int broken, double* out_secs) {
    if (!h || idx < 0) return 0;
    Detector* d = static_cast<Detector*>(h);
    const Params& p = d->p;
    Track& t = d->at(idx);
    if (out_secs) *out_secs = 0.0;
    if (!t.has_data) return 0;
    const double age = now - t.last_seen;
    const bool fresh = age <= p.link_s;

    if (t.faulted) {
        if (broken) t.saw_broken = true;
        if (!broken && t.saw_broken) {  // someone repaired it in the plan: start over
            t.faulted = false;
            t.saw_broken = false;
            t.fast_since = -1.0;
            t.seen_moving = false;
            return 0;
        }
        if (fresh && t.speed > p.move_speed) {
            if (t.fast_since < 0) t.fast_since = now;
            if (now - t.fast_since >= p.recover_s) {
                if (out_secs) *out_secs = now - t.fast_since;
                t.faulted = false;
                t.saw_broken = false;
                t.fast_since = -1.0;
                t.slow_since = -1.0;
                t.seen_moving = true;
                return 3;
            }
        } else {
            t.fast_since = -1.0;
        }
        return 0;
    }

    if (broken || !want_work) {  // standing still is expected
        t.slow_since = -1.0;
        t.seen_moving = false;
        return 0;
    }
    if (!fresh) {
        t.faulted = true;
        t.slow_since = -1.0;
        if (out_secs) *out_secs = age;
        return 2;
    }
    if (t.speed > p.move_speed) t.seen_moving = true;
    if (t.seen_moving && t.speed < p.stall_speed) {
        if (t.slow_since < 0) t.slow_since = now;
        if (now - t.slow_since >= p.stall_s) {
            if (out_secs) *out_secs = now - t.slow_since;
            t.faulted = true;
            t.slow_since = -1.0;
            return 1;
        }
    } else {
        t.slow_since = -1.0;
    }
    return 0;
}

int ft_version() { return 1; }

}  // extern "C"
