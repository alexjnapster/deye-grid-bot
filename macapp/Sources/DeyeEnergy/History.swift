import Foundation
import SQLite3

/// Reads the bot's history.db directly (read-only, no Python): chart samples, grid events and the
/// outage stats of history.py `period()`, ported line by line so the numbers match `deye_ctl.py history`.
/// Opened per call and closed again, so the app never holds a lock or a file handle on the bot's database.
enum HistoryDB {
    struct Result: Sendable {
        var samples: [Sample]
        var events: [GridEvent]
        var stats: [PeriodStat]
    }

    enum Failure: LocalizedError {
        case open(String), query(String)
        var errorDescription: String? {
            switch self {
            case .open(let s): return "history.db: \(s)"
            case .query(let s): return "history.db: \(s)"
            }
        }
    }

    /// `maxPoints`: the chart window is bucketed in SQL, so even a million rows cost one pass.
    static func load(path: String, hours: Int, tz: TimeZone, now: Date = Date(), maxPoints: Int = 300) throws -> Result {
        var db: OpaquePointer?
        let flags = SQLITE_OPEN_READONLY | SQLITE_OPEN_NOMUTEX
        guard sqlite3_open_v2(path, &db, flags, nil) == SQLITE_OK, let db else {
            let msg = db.map { String(cString: sqlite3_errmsg($0)) } ?? "cannot open"
            sqlite3_close(db)
            throw Failure.open(msg)
        }
        defer { sqlite3_close(db) }
        sqlite3_busy_timeout(db, 2000)
        let q = Query(db: db)
        let t = now.timeIntervalSince1970
        let start = t - Double(hours) * 3600

        // chart: buckets of (window / maxPoints); voltage averaged over grid-on rows only,
        // a bucket counts as "off" if any reading in it was off (outages are never smoothed away)
        let span = try q.rows("SELECT COUNT(*), MIN(ts) FROM samples WHERE ts >= ? AND ts <= ?", [start, t]) {
            ($0.double(0) ?? 0, $0.double(1) ?? start)
        }.first ?? (0, start)
        let toSample: (Row) -> Sample? = { s in
            Sample(t: Date(timeIntervalSince1970: s.double(0) ?? 0), voltage: s.double(1), soc: s.double(2),
                   grid: (s.double(3) ?? 0) > 0 ? "off" : "on")
        }
        if span.0 <= Double(maxPoints) {
            // few rows: every reading, as is
            let samples = try q.rows("""
                SELECT ts, CASE WHEN grid != 'off' THEN voltage END, soc, CASE WHEN grid = 'off' THEN 1 ELSE 0 END
                FROM samples WHERE ts >= ? AND ts <= ? ORDER BY ts
                """, [start, t], toSample)
            return try finish(q, samples: samples, start: start, t: t, tz: tz, now: now)
        }
        let width = max(1, (t - span.1) / Double(maxPoints))
        let samples: [Sample] = try q.rows("""
            SELECT MIN(ts), AVG(CASE WHEN grid != 'off' THEN voltage END), AVG(soc),
                   MAX(CASE WHEN grid = 'off' THEN 1 ELSE 0 END)
            FROM samples WHERE ts >= ? AND ts <= ?
            GROUP BY CAST((ts - ?) / ? AS INTEGER) ORDER BY 1
            """, [start, t, span.1, width], toSample)
        return try finish(q, samples: samples, start: start, t: t, tz: tz, now: now)
    }

    private static func finish(_ q: Query, samples: [Sample], start: Double, t: Double, tz: TimeZone, now: Date) throws -> Result {
        let events = try q.events(start, t)

        var cal = Calendar(identifier: .gregorian)
        cal.timeZone = tz
        let today = cal.startOfDay(for: now)
        func dayStart(_ n: Int) -> Double { (cal.date(byAdding: .day, value: -n, to: today) ?? today).timeIntervalSince1970 }
        let stats = try [("today", dayStart(0), t), ("yesterday", dayStart(1), dayStart(0)), ("week", dayStart(6), t)]
            .map { key, a, b in try q.period(key: key, start: a, end: b, now: t) }
        return Result(samples: samples, events: events, stats: stats)
    }

    /// Thin prepared-statement helper.
    typealias Row = Query.Row

    struct Query {
        let db: OpaquePointer

        struct Row {
            let stmt: OpaquePointer
            func double(_ i: Int32) -> Double? {
                sqlite3_column_type(stmt, i) == SQLITE_NULL ? nil : sqlite3_column_double(stmt, i)
            }
            func text(_ i: Int32) -> String? {
                guard let c = sqlite3_column_text(stmt, i) else { return nil }
                return String(cString: c)
            }
        }

        func rows<T>(_ sql: String, _ args: [Double], _ map: (Row) -> T?) throws -> [T] {
            var stmt: OpaquePointer?
            guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK, let stmt else {
                throw Failure.query(String(cString: sqlite3_errmsg(db)))
            }
            defer { sqlite3_finalize(stmt) }
            for (i, a) in args.enumerated() { sqlite3_bind_double(stmt, Int32(i + 1), a) }
            var out: [T] = []
            while true {
                let rc = sqlite3_step(stmt)
                if rc == SQLITE_ROW {
                    if let v = map(Row(stmt: stmt)) { out.append(v) }
                } else if rc == SQLITE_DONE {
                    return out
                } else {
                    throw Failure.query(String(cString: sqlite3_errmsg(db)))
                }
            }
        }

        func event(_ r: Row) -> GridEvent? {
            guard let ts = r.double(0), let s = r.text(1) else { return nil }
            return GridEvent(t: Date(timeIntervalSince1970: ts), state: s)
        }

        /// history.py `events()`: the last event at or before start, then those in (start, end].
        func events(_ start: Double, _ end: Double) throws -> [GridEvent] {
            try rows("SELECT ts, state FROM events WHERE ts <= ? ORDER BY ts DESC LIMIT 1", [start], event)
                + rows("SELECT ts, state FROM events WHERE ts > ? AND ts <= ? ORDER BY ts", [start, end], event)
        }

        /// history.py `period()`, same rules: time off counts any overlap; outages count those that
        /// started inside the window; the longest runs to the next "on" (or now).
        func period(key: String, start: Double, end end0: Double, now: Double) throws -> PeriodStat {
            let before = try rows("SELECT ts, state FROM events WHERE ts <= ? ORDER BY ts DESC LIMIT 1", [start], event).first
            let evs = try rows("SELECT ts, state FROM events WHERE ts > ? AND ts < ? ORDER BY ts", [start, end0], event)
            let end = min(end0, now)
            var covered = 0.0, off = 0.0, outages = 0, longest = 0.0
            var cur: (ts: Double, state: String)? = before.map { (start, $0.state) }
            var segments: [(Double, Double, String)] = []
            for e in evs {
                if let c = cur { segments.append((c.ts, e.t.timeIntervalSince1970, c.state)) }
                cur = (e.t.timeIntervalSince1970, e.state)
            }
            if let c = cur { segments.append((c.ts, end, c.state)) }
            for (a, b, s) in segments {
                covered += b - a
                if s == "off" { off += b - a }
            }
            for (i, e) in evs.enumerated() where e.state == "off" {
                outages += 1
                let ts = e.t.timeIntervalSince1970
                var next = evs[(i + 1)...].first { $0.state == "on" }?.t.timeIntervalSince1970
                if next == nil {
                    let after = try rows("SELECT ts FROM events WHERE ts >= ? AND state='on' ORDER BY ts LIMIT 1", [end]) { $0.double(0) }.first
                    next = after.map { min($0, now) } ?? min(end, now)
                }
                longest = max(longest, (next ?? ts) - ts)
            }
            let v = try rows("""
                SELECT MIN(voltage), AVG(voltage), MAX(voltage) FROM samples
                WHERE ts >= ? AND ts < ? AND grid='on' AND voltage IS NOT NULL
                """, [start, end]) { r in [r.double(0), r.double(1), r.double(2)] }.first ?? [nil, nil, nil]
            return PeriodStat(key: key, covered: covered, off: off, outages: outages, longest: longest,
                              vmin: v[0], vavg: v[1], vmax: v[2])
        }
    }
}
