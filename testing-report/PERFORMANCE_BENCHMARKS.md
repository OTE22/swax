# Speed, as measured

| What | Measured |
|---|---|
| `swax -p` until it answers with an error, computer idle | 2.3 s |
| Terminal ready for typing | 5.6 s alone, 9.5 to 12 s with five others starting |
| First token of `nemotron-3.5-super-vl:free` | 1.4 to 4.7 s |
| 8 real requests at once | all right, slowest 4.5 s |
| 40 agents at once, offline model | 6.1 s, 136 MB, all right |
| 150 messages in one chat | 0.10 s for each at first, 0.26 s at the end |
| 100 agents made and dropped | no growth of memory, handles or threads |
| Message of 100 KB with masking | 1.2 s |
| Extension host | 161 MB |

Not measured: time to start the extension alone, tokens for each second of each model, network use.
