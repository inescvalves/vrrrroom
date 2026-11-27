using System.Collections;
using System.IO;
using UnityEngine;

/// <summary>
/// Per-image think-aloud recorder for the ANALYSIS phase.
///
/// The microphone is opened ONCE at startup and kept open for the whole session,
/// so it never goes "cold" (no need to click to wake it). Recording is just a
/// flag: samples are appended to the buffer only while recording is true; the
/// rest of the time the ring buffer is still drained (and discarded) so it never
/// wraps.
///
/// Lifecycle, driven by UIManager:
///   StartRecording(imageName)  analysis of image N begins -> fresh buffer,
///                              filename fixed now from userID + imageName + timestamp.
///   PauseRecording()           confirmation screen -> stop appending, keep mic open.
///   ResumeRecording()          back to the same image -> append again.
///   StopRecording()            continue into the ellipse phase -> write
///                              [userID]_[imageName]_[ts].wav + .sync.csv.
///
/// Transcription + lesion detection are done OFFLINE on the server from the .wav.
///
/// Sync marks: at each start/resume a mark (audio_offset_s, session_time=Time.time,
/// wall_time=DateTime.Now) is recorded, so the pipeline can map each word's audio
/// time to the gaze frame, correct across pauses.
/// </summary>
public class SpeechRecognitionTestAnalysisPhase : MonoBehaviour
{
    [Header("Logger (for userID)")]
    public CSVLogger trialManager;

    [Header("Recording Settings")]
    [SerializeField] private int chunkDurationSeconds = 10;   // mic ring-buffer length
    [SerializeField] private int _recordingFrequency = 16000;

    private AudioClip clip;           // the always-open mic clip
    private bool micOpen;             // mic successfully opened
    private bool recording;           // appending samples to the buffer
    private string micDevice;
    private string savePath;          // fixed at StartRecording

    private System.Collections.Generic.List<float> _allSamples = new();
    private int _readPos = 0;         // ring-buffer read cursor (per channel)
    private int _recordingChannels = 1;

    // parallel OVERVIEW recording (independent buffer/read cursor) -> OverviewResults/
    private bool overviewRecording;
    private System.Collections.Generic.List<float> _overviewSamples = new();
    private int _overviewReadPos = 0;
    private string _overviewSavePath;

    private System.Collections.Generic.List<(double audioOffset, float session, string wall)> _syncMarks = new();

    double CurrentAudioOffsetSeconds() =>
        (_recordingChannels > 0 && _recordingFrequency > 0)
            ? (_allSamples.Count / (double)_recordingChannels) / _recordingFrequency : 0.0;

    // -------------------------------------------------------
    // Lifecycle
    // -------------------------------------------------------

    private void Start()
    {
        if (Microphone.devices.Length == 0)
            Debug.LogWarning("[SpeechRecognition] Unity sees NO microphone devices.");
        else
            Debug.Log("[SpeechRecognition] Microphones: " + string.Join(" | ", Microphone.devices));

        StartCoroutine(OpenMic());
    }

    // Open the mic once and keep it open for the whole session.
    private IEnumerator OpenMic()
    {
        if (Microphone.devices.Length == 0) yield break;

        micDevice = Microphone.devices[0];
        foreach (var d in Microphone.devices)
            if (d.Contains("Oculus")) micDevice = d;

        clip = Microphone.Start(micDevice, true, chunkDurationSeconds, _recordingFrequency);
        if (clip == null)
        {
            Debug.LogError($"[SpeechRecognition] Microphone.Start failed on '{micDevice}'.");
            yield break;
        }
        _recordingFrequency = clip.frequency;
        _recordingChannels = clip.channels;

        yield return new WaitUntil(() => Microphone.GetPosition(micDevice) > 0);

        _readPos = Microphone.GetPosition(micDevice);   // start reading from "now"
        micOpen = true;
        Debug.Log($"[SpeechRecognition] Mic open (kept open): {micDevice} " +
                  $"({_recordingFrequency} Hz, {_recordingChannels} ch)");
    }

    private void OnDisable()
    {
        if (micOpen && micDevice != null) Microphone.End(micDevice);
        micOpen = false;
    }

    private void Update()
    {
        if (!micOpen || clip == null) return;
        // Always drain the ring buffer so it never wraps; keep the data only while recording.
        DrainRing(Microphone.GetPosition(micDevice), recording);
        if (overviewRecording) DrainRingOverview(Microphone.GetPosition(micDevice));
    }

    // -------------------------------------------------------
    // Public API — called by UIManager
    // -------------------------------------------------------

    public void StartRecording(string imageName)
    {
        savePath = BuildSavePath(imageName);
        _allSamples.Clear();
        _syncMarks.Clear();
        _readPos = micOpen ? Microphone.GetPosition(micDevice) : 0;  // record from now
        AddSyncMark();                                               // offset 0, now
        recording = true;
        Debug.Log($"[SpeechRecognition] Start — {Path.GetFileName(savePath)}");
    }

    public void PauseRecording()
    {
        if (!recording) return;
        DrainRing(Microphone.GetPosition(micDevice), true);   // capture the tail
        recording = false;
        Debug.Log($"[SpeechRecognition] Pause — {_allSamples.Count} samples held.");
    }

    public void ResumeRecording()
    {
        if (recording) return;
        _readPos = micOpen ? Microphone.GetPosition(micDevice) : 0; // resume from now
        AddSyncMark();                                              // offset = seconds so far
        recording = true;
        Debug.Log("[SpeechRecognition] Resume.");
    }

    public void StopRecording()
    {
        if (recording)
        {
            DrainRing(Microphone.GetPosition(micDevice), true);   // capture the tail
            recording = false;
        }

        if (_allSamples.Count == 0 || string.IsNullOrEmpty(savePath))
        {
            Debug.LogWarning("[SpeechRecognition] Stop — nothing recorded.");
            return;
        }

        float[] samples = _allSamples.ToArray();
        byte[] wavBytes = EncodeAsWAV(samples, _recordingFrequency, _recordingChannels);
        File.WriteAllBytes(savePath, wavBytes);

        // synchronization file: map audio time -> SessionTime and wall clock
        string syncPath = System.IO.Path.ChangeExtension(savePath, ".sync.csv");
        var sb = new System.Text.StringBuilder("audio_offset_s,session_time,wall_time\n");
        foreach (var m in _syncMarks)
            sb.AppendLine($"{m.audioOffset.ToString(System.Globalization.CultureInfo.InvariantCulture)}," +
                          $"{m.session.ToString("F4", System.Globalization.CultureInfo.InvariantCulture)},{m.wall}");
        System.IO.File.WriteAllText(syncPath, sb.ToString());

        Debug.Log($"[SpeechRecognition] Stop — saved {Path.GetFileName(savePath)} (+ .sync.csv)");

        _allSamples.Clear();
        _syncMarks.Clear();
        savePath = null;
    }

    // -------------------------------------------------------
    // Overview-phase recording (parallel, independent of the analysis recording)
    // -------------------------------------------------------

    public void StartOverviewRecording(string imageName)
    {
        if (!micOpen) { Debug.LogWarning("[SpeechRecognition] Overview: mic not open."); return; }
        _overviewSavePath = BuildOverviewSavePath(imageName);
        _overviewSamples.Clear();
        _overviewReadPos = Microphone.GetPosition(micDevice);   // from now
        overviewRecording = true;
        Debug.Log($"[SpeechRecognition] Overview start — {Path.GetFileName(_overviewSavePath)}");
    }

    public void StopOverviewRecording()
    {
        if (!overviewRecording) return;
        DrainRingOverview(Microphone.GetPosition(micDevice));    // capture the tail
        overviewRecording = false;

        if (_overviewSamples.Count == 0 || string.IsNullOrEmpty(_overviewSavePath))
        {
            Debug.LogWarning("[SpeechRecognition] Overview stop — nothing recorded.");
            return;
        }

        float[] samples = _overviewSamples.ToArray();
        byte[] wavBytes = EncodeAsWAV(samples, _recordingFrequency, _recordingChannels);
        File.WriteAllBytes(_overviewSavePath, wavBytes);
        Debug.Log($"[SpeechRecognition] Overview stop — saved {Path.GetFileName(_overviewSavePath)}");

        _overviewSamples.Clear();
        _overviewSavePath = null;
    }

    // Independent ring drain for the overview buffer (non-destructive reads).
    private void DrainRingOverview(int pos)
    {
        if (clip == null || pos == _overviewReadPos) return;
        int ring = clip.samples;
        if (pos > _overviewReadPos)
        {
            AppendFramesTo(_overviewSamples, _overviewReadPos, pos - _overviewReadPos);
        }
        else   // wrapped
        {
            int tail = ring - _overviewReadPos;
            if (tail > 0) AppendFramesTo(_overviewSamples, _overviewReadPos, tail);
            if (pos > 0) AppendFramesTo(_overviewSamples, 0, pos);
        }
        _overviewReadPos = pos;
    }

    private string BuildOverviewSavePath(string imageName)
    {
#if UNITY_ANDROID && !UNITY_EDITOR
        string folder = Path.Combine(Application.persistentDataPath, "OverviewResults");
#else
        string projectRoot = Path.GetFullPath(Path.Combine(Application.dataPath, ".."));
        string folder = Path.Combine(projectRoot, "OverviewResults");
#endif
        Directory.CreateDirectory(folder);

        string safeImage = SanitizeFileName(imageName);
        string userID = trialManager != null ? trialManager.userID : "unknown";
        string timestamp = System.DateTime.Now.ToString("yyyyMMdd_HHmmss");
        return Path.Combine(folder, $"User{userID}_{safeImage}_{timestamp}_overview.wav");
    }

    // -------------------------------------------------------
    // Internals
    // -------------------------------------------------------

    private void AddSyncMark()
    {
        _syncMarks.Add((CurrentAudioOffsetSeconds(), Time.time,
                        System.DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss.fff")));
    }

    // Read from _readPos to pos (handling wrap). Append to the buffer only if keep.
    private void DrainRing(int pos, bool keep)
    {
        if (clip == null || pos == _readPos) return;
        int ring = clip.samples;   // frames per channel in the ring buffer

        if (pos > _readPos)
        {
            if (keep) AppendFrames(_readPos, pos - _readPos);
        }
        else   // wrapped
        {
            int tail = ring - _readPos;
            if (keep && tail > 0) AppendFrames(_readPos, tail);
            if (keep && pos > 0) AppendFrames(0, pos);
        }
        _readPos = pos;
    }

    private void AppendFrames(int startFrame, int frameCount) =>
        AppendFramesTo(_allSamples, startFrame, frameCount);

    private void AppendFramesTo(System.Collections.Generic.List<float> dst, int startFrame, int frameCount)
    {
        if (frameCount <= 0) return;
        float[] buf = new float[frameCount * _recordingChannels];
        clip.GetData(buf, startFrame);
        dst.AddRange(buf);
    }

    private string BuildSavePath(string imageName)
    {
#if UNITY_ANDROID && !UNITY_EDITOR
        string folder = Path.Combine(Application.persistentDataPath, "AudioRecording");
#else
        string projectRoot = Path.GetFullPath(Path.Combine(Application.dataPath, ".."));
        string folder = Path.Combine(projectRoot, "AudioRecording");
#endif
        Directory.CreateDirectory(folder);

        string safeImage = SanitizeFileName(imageName);
        string userID = trialManager != null ? trialManager.userID : "unknown";
        string timestamp = System.DateTime.Now.ToString("yyyyMMdd_HHmmss");
        return Path.Combine(folder, $"User{userID}_{safeImage}_{timestamp}.wav");
    }

    private static string SanitizeFileName(string name)
    {
        if (string.IsNullOrEmpty(name)) return "unknown";
        foreach (char c in Path.GetInvalidFileNameChars())
            name = name.Replace(c, '_');
        return name;
    }

    private byte[] EncodeAsWAV(float[] samples, int frequency, int channels)
    {
        using var ms = new MemoryStream(44 + samples.Length * 2);
        using var writer = new BinaryWriter(ms);
        writer.Write("RIFF".ToCharArray());
        writer.Write(36 + samples.Length * 2);
        writer.Write("WAVE".ToCharArray());
        writer.Write("fmt ".ToCharArray());
        writer.Write(16);
        writer.Write((ushort)1);
        writer.Write((ushort)channels);
        writer.Write(frequency);
        writer.Write(frequency * channels * 2);
        writer.Write((ushort)(channels * 2));
        writer.Write((ushort)16);
        writer.Write("data".ToCharArray());
        writer.Write(samples.Length * 2);
        foreach (var s in samples)
            writer.Write((short)(Mathf.Clamp(s, -1f, 1f) * short.MaxValue));
        return ms.ToArray();
    }
}