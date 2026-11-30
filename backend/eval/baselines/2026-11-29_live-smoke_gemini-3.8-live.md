# Gemini Live smoke test: gemini-3.8-live

Date: 2026-11-29 11:51 · region us-central1 · mode adc

| Step | Result | Detail |
|---|---|---|
| connect | PASS | 5564 ms; features {'affective_dialog': True, 'proactive_audio': True, 'tuned_vad': True, 'screen_input': True, 'fallback_used': False} |
| speak | PASS | time to first audio 2871 ms, 2.2 s of audio, transcript: 'Please check the batch run audit table.' |
| tool call | PASS | calls: [('show_on_screen', {'panel': 'rollback'})] |
| screen | PASS | answer: 'The number written on the screen is 4711.' |
| mic path | PASS | input transcription: 'Please check the batch run audit table.' |
| resumption | info | 5 session-resumption update(s) seen |

**5/5 checks passed.**
