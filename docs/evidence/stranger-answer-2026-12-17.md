# Stranger test: agent answer, 2026-12-17 22:55Z

This is the verbatim output of the Claude Code command below. The agent had only the nyc-live MCP server, installed from GitHub into a clean HOME and uv cache, and a data dir filled by one `nyc-collect backfill`. See docs/verification.md for the commands.

```
claude -p "What is happening in NYC right now, and is any of it unusual? Cite sources and how fresh each is." --mcp-config stranger-mcp.json --strict-mcp-config --allowedTools "mcp__nyc-live__*"
```

---

I checked at **5:55 pm ET on Thu Dec 17** (22:55 UTC) using the `nyc-live` feeds. The short answer is that the city looks like a normal weekday evening rush. Only one thing was flagged as unusual, and it's a small drop in 311 complaints from two days ago.

## What's happening now

| Area | What the data shows | Source | How fresh |
|---|---|---|---|
| **Weather** | 5 °C, clear, no precipitation expected over the next few hours. No National Weather Service alerts. | NWS, Central Park station | Observed 4:51 pm ET (~1 h old) |
| **Subway** | 864 trains running, 35 active alerts. The 6, 7 and F have the most. | MTA live train and alert feeds | ~6 s old (alerts ~5 min) |
| **Commuter rail** | LIRR: 182 trips, median delay 16 s. Metro-North: 210 trips, median delay 180 s, but only 42 trips report delays, so that figure is shaky. 7 alerts. | MTA LIRR / Metro-North feeds | Seconds old |
| **Ferry** | 48 trips running | NYC Ferry | Seconds old |
| **Citi Bike** | 31,938 bikes and 35,654 docks free across 2,485 stations; 204 stations empty | Citi Bike live feed | ~2 min old |
| **Events** | 115 permitted events under way, 35 more later today. Mostly youth sports, after-school programs and a greenmarket. Nothing large. | NYC permitted events | Fetched now (the source gives no publish time) |
| **Street closures** | 1,364 closed segments today, mostly construction and crane permits. 14 started today, e.g. Melrose St in Bushwick for transit work and Jane St in the West Village for a crane. | NYC DOT closures | Fetched now; updated daily |
| **Subway elevators** | 32 out of service | MTA elevator outages | Fetched now |
| **Air quality** | AQI 56–59 ("Moderate") | Open-Meteo model estimate, not an EPA monitor | Generated 5:00 pm ET |
| **311 complaints** | 10,441 in the latest 24 h of published data. Top complaint is illegal parking (1,759), then residential noise and heat/hot water. | NYC Open Data | **39 h behind** |
| **Crashes** | Dec 14: 209 crashes, 127 injured, 0 killed | NYPD collisions data | **~3 days behind**; that day may be incomplete |

**Subway and rail incidents in the last 2 hours:**
- **A/B/C/D:** a train's brakes went on near 145 St. Downtown A has severe delays; B/C/D have delays.
- **6/6X:** delays in both directions after an investigation at 103 St.
- **J/Z:** delays after a train's brakes went on at Chambers St.
- **2/3:** uptown delays after police were called to a disruptive person on a train at 96 St.
- **Q:** Manhattan-bound delays after a train with a door problem was taken out of service at Sheepshead Bay.
- **Metro-North:** the 4:53 pm Grand Central → North White Plains and the 5:00 pm return are both running 10–15 min late.

None of these is out of the ordinary for rush hour, but the A is the one to avoid right now.

## Is any of it unusual?

The system compares each number against the same time slot over the last 8 weeks. Only three numbers had enough history to compare:

- **311 complaints, Tue Dec 15: below usual.** There were 10,537 against a typical 12,090 for a Tuesday, about 13% low and under the normal range of 11,224–12,318. The NYC Open Data feed is published late, so late records could still close some of the gap. Treat it as a mild signal, not an event.
- **Crashes, Sun Dec 13: normal.** 211 against a typical 222.
- **Crash injuries, Sun Dec 13: normal.** 122 against a typical 133.

**16 other numbers couldn't be checked** because there isn't enough stored history yet. That covers subway alerts, train counts, rail delays, Citi Bike, weather, air quality, elevators, events and closures. So "nothing unusual" here means they weren't checked, not that they're confirmed normal.

## Data I couldn't get

- **Buses and 511 traffic incidents:** these feeds aren't set up (missing API keys), so I have no bus or road-incident data.
- **Crowd counts from street cameras:** the camera-based counter hasn't produced any data yet.
- **Change history:** the log of what started and cleared isn't recording yet, so the "last 2 hours" list above only covers subway and rail alerts, events and closures.
- **Commuter rail alerts timestamp:** the feed's publish time says 9:40 am ET, but it contains alerts from 5:51 pm. That timestamp is probably unreliable; the alerts themselves look current.
- **Event records:** a few list an end time before their start time. This is minor and doesn't change the counts.

If you need a specific borough, line or area, I can check that.
