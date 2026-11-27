using System;
using System.Collections;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using UnityEngine;
using UnityEngine.UI;
using UnityEngine.Events;
using TMPro;

/// <summary>
/// Overview between the annotation confirmation of one image and the analysis
/// phase of the NEXT image. ONE lesion per screen; reviewed with the controller:
///   RIGHT -> next lesion; on the LAST lesion -> next image's analysis phase.
///   LEFT  -> previous lesion; on the FIRST lesion it is BLOCKED.
/// Each screen shows:
///   - lesion name  = the REFLACX label
///   - counter "i / n"
///   - details (certainty, time)
///   - transcription restricted to the interval WHEN that lesion was said
///   - heatmap for the same interval (driven via onLesionInterval)
/// The image and heatmap are hidden while "Detecting…" and when there are no
/// lesions; they appear only on a lesion screen.
/// </summary>
public class LesionOverviewPanel : MonoBehaviour
{
    public class Lesion
    {
        public string mention, abnormality, certainty, sessionTime, wallTime;
        public float start = float.NaN;                       // parsed session_time
        // Lesion Name is ALWAYS the REFLACX label (English), which the detection writes in
        // 'abnormality' from the ontology. The Portuguese spoken form stays in 'mention'.
        public string Label => !string.IsNullOrEmpty(abnormality) ? abnormality : "(unnamed finding)";
    }

    struct Word { public string text; public float t; }

    [Header("Root")]
    public GameObject panel;

    [Header("Content (TMP)")]
    public TMP_Text titleText;            // REFLACX label
    public TMP_Text counterText;          // "2 / 5"
    public TMP_Text detailsText;          // certainty / time (optional)
    public TMP_Text transcriptionText;    // dictation in this lesion's interval
    public TMP_Text statusText;           // "Detecting…" / "No lesions" (optional)
    public Image imagePreview;         // optional CXR sprite
    public RawImage heatmapImage;         // optional heatmap display
    [Tooltip("Instruction objects shown ONLY on the training distance-calibration image, and only AFTER 'Detecting…' (like Lesion Name). Link the 'Overview Instruction' GameObjects here.")]
    public GameObject[] overviewInstructions;
    [Tooltip("Objects hidden during 'Detecting…' and shown afterwards on EVERY image (e.g. the 'Press right button…' navigation hint).")]
    public GameObject[] hideWhileDetecting;
    [Tooltip("Objects shown ONLY when a lesion is displayed (same timing as 'Lesion Name'), e.g. 'Details 2' inside Transcription.")]
    public GameObject[] lesionOnlyObjects;

    [Header("Data source")]
    [Tooltip("Folder with <UserID>_lesion_mentions.csv and <...>_words.csv. " +
             "Empty = <persistentDataPath>/AudioRecording.")]
    public string audioRecordingFolder = "";
    public string csvSuffix = "_lesion_mentions.csv";
    public string fallbackCsv = "lesion_mentions.csv";
    [Tooltip("ontology_EN_PT.json — maps any EN/PT surface to the canonical REFLACX label (the Lesion Name). " +
             "Assign the file as a TextAsset. If empty, the detected 'abnormality' is used as-is.")]
    public TextAsset ontologyJson;

    [Header("Behaviour")]
    [Tooltip("Transcription (and heatmap) window around the lesion's timestamp: " +
             "[t - pad, t + pad] seconds.")]
    public float intervalPaddingSeconds = 1.5f;
    public bool waitForDetection = true;
    public float pollSeconds = 1.5f;
    public int maxWaitSeconds = 20;
    [Tooltip("Once the image's *_words.csv exists (transcription+detection ran), " +
             "wait only this long for a lesion row before deciding there are none.")]
    public float noLesionGraceSeconds = 2f;
    [Tooltip("Longest side (px) of the CXR in the overview; it is resized to the " +
             "sprite's aspect so it keeps the image's proportions (and the heatmap aligns).")]
    public float maxImagePixels = 600f;

    [Header("Heatmap")]
    public IntervalHeatmapRenderer heatmapRenderer;      // renders the interval heatmap

    [Header("Events")]
    public UnityEvent onContinue;                         // -> next image's analysis phase
    [Serializable] public class IntervalEvent : UnityEvent<float, float> { }
    public IntervalEvent onLesionInterval;               // (startSession, endSession) for the heatmap

    readonly List<Lesion> _lesions = new List<Lesion>();
    readonly List<Word> _words = new List<Word>();
    string _fullText = "";
    string _userID = "", _imageName = "";
    Sprite _imageSprite;                 // kept so the image is shown only on a lesion screen
    int _index;
    bool _ready;
    bool _showInstruction;               // this is the distance-calibration image (training)
    Coroutine _poll;

    // enable/disable the linked "Overview Instruction" objects
    void SetInstructions(bool on)
    {
        if (overviewInstructions == null) return;
        foreach (var go in overviewInstructions)
            if (go) go.SetActive(on);
    }

    // enable/disable the objects hidden during "Detecting…" (shown on every image after)
    void SetHideWhileDetecting(bool on)
    {
        if (hideWhileDetecting == null) return;
        foreach (var go in hideWhileDetecting)
            if (go) go.SetActive(on);
    }

    // enable/disable the objects shown only when a lesion is displayed (like "Lesion Name")
    void SetLesionOnly(bool on)
    {
        if (lesionOnlyObjects == null) return;
        foreach (var go in lesionOnlyObjects)
            if (go) go.SetActive(on);
    }

    // Hide the overview at startup so its text (title, transcription, etc.) never
    // shows over the earlier screens (analysis, annotation, confirmation).
    void Awake()
    {
        SetText(titleText, ""); SetText(counterText, ""); SetText(detailsText, "");
        SetText(transcriptionText, ""); SetStatus("");
        SetInstructions(false);
        SetHideWhileDetecting(false);
        SetLesionOnly(false);
        if (panel && panel != gameObject) panel.SetActive(false);
        gameObject.SetActive(false);
    }

    // ---------------------------------------------------------------- API
    public void Show(string userID, string imageName, Sprite imageSprite = null, bool showInstruction = false)
    {
        gameObject.SetActive(true);                               // so coroutines can run even if the GO was off
        if (panel && panel != gameObject) panel.SetActive(true);

        _showInstruction = showInstruction;   // the head-calibration image
        SetInstructions(_showInstruction);    // Overview Instruction: whole overview, calib image only (incl. "Detecting…")
        SetHideWhileDetecting(false);         // hidden during "Detecting…"
        SetLesionOnly(false);                 // "Details 2" etc.: only when a lesion is shown

        _imageSprite = imageSprite;
        if (imagePreview)
        {
            if (imageSprite != null)
            {
                imagePreview.sprite = imageSprite;
                imagePreview.preserveAspect = false;
                // size the CXR rect to the sprite's aspect (keeps the image's real
                // proportions, like the analysis image; heatmap child fills it).
                float sw = imageSprite.rect.width, sh = imageSprite.rect.height;
                if (sw > 0 && sh > 0)
                {
                    float scale = maxImagePixels / Mathf.Max(sw, sh);
                    imagePreview.rectTransform.sizeDelta = new Vector2(sw * scale, sh * scale);
                }
            }
            imagePreview.enabled = false;                        // hidden while "Detecting…"
        }
        if (heatmapRenderer) heatmapRenderer.Clear();            // no heatmap while "Detecting…"

        _lesions.Clear();
        _index = 0;
        _ready = false;
        _userID = userID; _imageName = imageName;
        LoadWords(userID, imageName);
        if (heatmapRenderer) heatmapRenderer.Load(userID, imageName);
        SetText(titleText, ""); SetText(counterText, ""); SetText(detailsText, "");
        SetText(transcriptionText, _fullText);
        SetStatus("Detecting…");

        if (_poll != null) StopCoroutine(_poll);
        _poll = StartCoroutine(LoadLesions(userID, imageName));
    }

    public void Hide()
    {
        if (_poll != null) { StopCoroutine(_poll); _poll = null; }
        if (panel && panel != gameObject) panel.SetActive(false);
        gameObject.SetActive(false);                              // hide the whole overview
    }

    /// <summary>RIGHT: next lesion, or advance to the next image on the last / when empty.</summary>
    public void HandleRightButton()
    {
        if (!_ready) return;
        if (_lesions.Count == 0 || _index >= _lesions.Count - 1) { Continue(); return; }
        _index++;
        Display();
    }

    /// <summary>LEFT: previous lesion; blocked on the first one.</summary>
    public void HandleLeftButton()
    {
        if (!_ready) return;
        if (_index <= 0) return;
        _index--;
        Display();
    }

    public void Continue()
    {
        Hide();
        onContinue?.Invoke();
    }

    // ---------------------------------------------------------------- display
    void Display()
    {
        if (_lesions.Count == 0)
        {
            // single clean screen: the message goes in the STATUS text (replaces "Detecting…")
            SetText(titleText, "");
            SetText(counterText, "");
            SetText(detailsText, "");
            SetText(transcriptionText, "");
            SetStatus("No lesions detected.\nPlease press right button to continue.");
            SetLesionOnly(false);                             // no lesion -> "Details 2" off (like Lesion Name)
            SetHideWhileDetecting(true);                      // nav hint still needed to continue
            if (imagePreview) imagePreview.enabled = false;   // hide CXR
            if (heatmapRenderer) heatmapRenderer.Clear();     // hide heatmap
            return;
        }

        // a lesion is shown -> reveal the image + the lesion-only objects (like Lesion Name)
        if (imagePreview) imagePreview.enabled = _imageSprite != null;
        SetLesionOnly(true);                 // "Details 2" on, together with Lesion Name
        SetHideWhileDetecting(true);

        var l = _lesions[_index];
        // window: 1.5 s before and after the moment the lesion was said
        float start = float.IsNaN(l.start) ? float.NaN : l.start - intervalPaddingSeconds;
        float end = float.IsNaN(l.start) ? float.PositiveInfinity : l.start + intervalPaddingSeconds;

        SetText(titleText, CanonLabel(l));                   // canonical REFLACX label (EN)
        SetText(counterText, $"{_index + 1} / {_lesions.Count}");

        var sb = new StringBuilder();
        if (!string.IsNullOrEmpty(l.certainty)) sb.AppendLine($"Certainty: {l.certainty}");
        if (!string.IsNullOrEmpty(l.mention)) sb.AppendLine($"Mentioned as: \"{l.mention}\"");
        SetText(detailsText, sb.ToString().TrimEnd());

        SetText(transcriptionText, TranscriptionInInterval(start, end, l.mention));

        // heatmap for the same interval
        if (!float.IsNaN(start))
        {
            float e = float.IsPositiveInfinity(end) ? float.MaxValue : end;
            if (heatmapRenderer) heatmapRenderer.Render(start, e);
            onLesionInterval?.Invoke(start, e);
        }
        else if (heatmapRenderer) heatmapRenderer.Clear();
    }

    // words whose session_time is in [start, end); falls back to the full text
    // when there are no valid timestamps yet (before the .sync.csv exists).
    string TranscriptionInInterval(float start, float end, string mention)
    {
        if (_words.Count == 0) return _fullText;
        if (float.IsNaN(start)) return Highlight(_fullText, mention);

        var sb = new StringBuilder();
        foreach (var w in _words)
            if (!float.IsNaN(w.t) && w.t >= start && w.t < end)
                sb.Append(w.text).Append(' ');

        string slice = sb.ToString().Trim();
        return string.IsNullOrEmpty(slice) ? Highlight(_fullText, mention)
                                           : Highlight(slice, mention);
    }

    // ---------------------------------------------------------------- loading
    IEnumerator LoadLesions(string userID, string imageName)
    {
        float waited = 0f;
        while (true)
        {
            var rows = ReadLesionsFor(userID, imageName, out bool fileExists);
            if (rows.Count > 0)
            {
                Dedupe(rows);
                _ready = true;
                SetStatus("");
                ExportOverviewResults();        // fixations + detection per lesion -> OverviewResults/
                Display();
                yield break;
            }
            // Detection is DONE once the image's words.csv exists; if no lesion row
            // appeared by the short grace, there are genuinely none — don't wait 20s.
            bool detectionDone = _words.Count > 0;
            if (detectionDone && waited >= noLesionGraceSeconds)
            {
                _ready = true;
                Display();                      // -> "No lesions detected"
                yield break;
            }
            if (!waitForDetection || waited >= maxWaitSeconds)
            {
                _ready = true;
                Display();
                yield break;
            }
            yield return new WaitForSeconds(pollSeconds);
            waited += pollSeconds;
        }
    }

    // ---------------------------------------------------------------- export
    // Write, for each lesion of this image, the fixations used in its heatmap (the
    // "heatmap coordinates considered") together with the detection info, into
    // <projectRoot|persistentDataPath>/OverviewResults/<UserID>_overview.csv.
    void ExportOverviewResults()
    {
        if (heatmapRenderer == null || _lesions.Count == 0) return;
        try
        {
#if UNITY_ANDROID && !UNITY_EDITOR
            string folder = Path.Combine(Application.persistentDataPath, "OverviewResults");
#else
            string folder = Path.Combine(Path.GetFullPath(Path.Combine(Application.dataPath, "..")), "OverviewResults");
#endif
            if (!Directory.Exists(folder)) Directory.CreateDirectory(folder);

            string safeUser = string.IsNullOrEmpty(_userID) ? "unknown" : _userID;
            string path = Path.Combine(folder, $"{safeUser}_overview.csv");
            bool exists = File.Exists(path);

            var sb = new StringBuilder();
            if (!exists)
                sb.AppendLine("UserID,ImageName,LesionLabel,Certainty,Mention,LesionSessionTime," +
                              "IntervalStart,IntervalEnd,FixationIndex,FixationX,FixationY," +
                              "FixationDuration,FixationStart,FixationEnd,Samples");

            var ic = CultureInfo.InvariantCulture;
            foreach (var l in _lesions)
            {
                float start = float.IsNaN(l.start) ? float.NaN : l.start - intervalPaddingSeconds;
                float end = float.IsNaN(l.start) ? float.NaN : l.start + intervalPaddingSeconds;

                string baseCols =
                    $"{Csv(safeUser)},{Csv(_imageName)},{Csv(CanonLabel(l))},{Csv(l.certainty)},{Csv(l.mention)}," +
                    $"{Csv(l.sessionTime)},{F(start, ic)},{F(end, ic)}";

                var fixes = float.IsNaN(start) ? new List<IntervalHeatmapRenderer.FixationInfo>()
                                               : heatmapRenderer.DetectFixations(start, end);
                if (fixes.Count == 0)
                {
                    sb.AppendLine(baseCols + ",-1,,,,,,");   // lesion with no fixations in the window
                    continue;
                }
                for (int k = 0; k < fixes.Count; k++)
                {
                    var f = fixes[k];
                    sb.AppendLine(baseCols +
                        $",{k},{f.x.ToString("F5", ic)},{f.y.ToString("F5", ic)}," +
                        $"{f.duration.ToString("F4", ic)},{f.tStart.ToString("F4", ic)},{f.tEnd.ToString("F4", ic)},{f.samples}");
                }
            }

            File.AppendAllText(path, sb.ToString(), Encoding.UTF8);
            Debug.Log($"[LesionOverview] Overview results written to: {path}");
        }
        catch (Exception e)
        {
            Debug.LogWarning($"[LesionOverview] Could not write OverviewResults: {e.Message}");
        }
    }

    static string F(float v, CultureInfo ic) => float.IsNaN(v) ? "" : v.ToString("F4", ic);

    // minimal CSV escaping for free-text fields (labels/mentions may contain commas)
    static string Csv(string s)
    {
        s = s ?? "";
        if (s.IndexOf(',') >= 0 || s.IndexOf('"') >= 0 || s.IndexOf('\n') >= 0)
            return "\"" + s.Replace("\"", "\"\"") + "\"";
        return s;
    }

    // ---------------------------------------------------------------- ontology
    Dictionary<string, string> _surfaceToLabel;   // normalized surface (en/pt) -> canonical REFLACX label

    // Resolve a lesion to a canonical REFLACX label (English) using the ontology:
    // match the detected abnormality, else the spoken mention, against every EN/PT
    // surface. Falls back to the raw abnormality if nothing matches / no ontology.
    string CanonLabel(Lesion l)
    {
        if (_surfaceToLabel == null) BuildOntology();
        if (_surfaceToLabel.Count > 0)
        {
            foreach (var cand in new[] { l.abnormality, l.mention })
            {
                if (string.IsNullOrWhiteSpace(cand)) continue;
                if (_surfaceToLabel.TryGetValue(NormTerm(cand), out var lab)) return lab;
            }
        }
        return l.Label;   // fallback: the detected abnormality (or "(unnamed finding)")
    }

    void BuildOntology()
    {
        _surfaceToLabel = new Dictionary<string, string>();
        if (ontologyJson == null || string.IsNullOrEmpty(ontologyJson.text)) return;
        if (!(MiniJson.Parse(ontologyJson.text) is Dictionary<string, object> root)) return;

        foreach (var kv in root)
        {
            string label = kv.Key;
            if (string.IsNullOrEmpty(label) || label.StartsWith("_")) continue;   // skip meta keys
            if (!(kv.Value is Dictionary<string, object> entry)) continue;

            _surfaceToLabel[NormTerm(label)] = label;                             // the label itself
            if (entry.TryGetValue("mention", out var mo) && mo is Dictionary<string, object> men)
            {
                foreach (var lang in new[] { "en", "pt" })
                    if (men.TryGetValue(lang, out var arr) && arr is List<object> list)
                        foreach (var o in list)
                            if (o is string surf && !string.IsNullOrWhiteSpace(surf))
                                _surfaceToLabel[NormTerm(surf)] = label;
            }
        }
    }

    // lowercase, trim, strip accents (so "condensação" == "condensacao")
    static string NormTerm(string s)
    {
        s = (s ?? "").Trim().ToLowerInvariant();
        var n = s.Normalize(NormalizationForm.FormD);
        var sb = new StringBuilder(n.Length);
        foreach (var ch in n)
            if (CharUnicodeInfo.GetUnicodeCategory(ch) != UnicodeCategory.NonSpacingMark)
                sb.Append(ch);
        return sb.ToString();
    }

    void Dedupe(List<Lesion> rows)
    {
        _lesions.Clear();
        var seen = new HashSet<string>();
        foreach (var r in rows)
        {
            if (string.IsNullOrWhiteSpace(r.Label)) continue;
            if (!seen.Add((r.Label + "|" + r.certainty).ToLowerInvariant())) continue;
            _lesions.Add(r);
        }
    }

    // ---------------------------------------------------------------- helpers
    static void SetText(TMP_Text t, string s) { if (t) t.text = s; }

    void SetStatus(string s)
    {
        if (statusText)
        {
            statusText.text = s;
            statusText.gameObject.SetActive(!string.IsNullOrEmpty(s));
        }
    }

    static string Highlight(string full, string mention)
    {
        if (string.IsNullOrEmpty(full) || string.IsNullOrEmpty(mention)) return full;
        int i = full.IndexOf(mention, StringComparison.OrdinalIgnoreCase);
        if (i < 0) return full;
        return full.Substring(0, i) + "<b><color=#FFD400>" + full.Substring(i, mention.Length)
             + "</color></b>" + full.Substring(i + mention.Length);
    }

    static float ParseTime(string s)
    {
        return float.TryParse(s, NumberStyles.Float, CultureInfo.InvariantCulture, out float v)
             ? v : float.NaN;
    }

    string FolderPath() =>
        !string.IsNullOrEmpty(audioRecordingFolder) ? audioRecordingFolder :
#if UNITY_ANDROID && !UNITY_EDITOR
        Path.Combine(Application.persistentDataPath, "AudioRecording");
#else
        Path.Combine(Path.GetFullPath(Path.Combine(Application.dataPath, "..")), "AudioRecording");
#endif

    // "4" and "User4" compare equal (files/columns use "User4", gaze uses "4").
    static string NormUser(string s)
    {
        s = (s ?? "").Trim();
        return s.StartsWith("User", StringComparison.OrdinalIgnoreCase) ? s.Substring(4) : s;
    }

    // load word + session_time from <UserID>_<image>_<ts>_words.csv
    void LoadWords(string userID, string imageName)
    {
        _words.Clear();
        _fullText = "";
        try
        {
            foreach (var f in Directory.GetFiles(FolderPath(), "*_words.csv"))
            {
                string n = Path.GetFileName(f);
                string firstTok = n.Split('_')[0];
                if (!string.IsNullOrEmpty(userID) &&
                    !string.Equals(NormUser(firstTok), NormUser(userID), StringComparison.OrdinalIgnoreCase))
                    continue;
                if (!n.Contains("_" + imageName + "_")) continue;

                var all = File.ReadAllLines(f, Encoding.UTF8);
                if (all.Length < 2) continue;
                var h = ParseCsvLine(all[0]);
                int iWord = IndexOf(h, "word");
                int iSes = IndexOf(h, "session_time");
                if (iWord < 0) continue;

                var sb = new StringBuilder();
                for (int i = 1; i < all.Length; i++)
                {
                    var c = ParseCsvLine(all[i]);
                    if (iWord >= c.Length) continue;
                    string w = c[iWord];
                    float t = (iSes >= 0 && iSes < c.Length) ? ParseTime(c[iSes]) : float.NaN;
                    _words.Add(new Word { text = w, t = t });
                    sb.Append(w).Append(' ');
                }
                _fullText = sb.ToString().Trim();
                return;
            }
        }
        catch { }
    }

    // ---------------------------------------------------------------- CSV
    List<Lesion> ReadLesionsFor(string userID, string imageName, out bool fileExists)
    {
        var rows = new List<Lesion>();
        string folder = FolderPath();
        string[] candidates =
        {
            Path.Combine(folder, userID + csvSuffix),            // 4_lesion_mentions.csv
            Path.Combine(folder, "User" + NormUser(userID) + csvSuffix), // User4_lesion_mentions.csv
            Path.Combine(folder, fallbackCsv),                  // lesion_mentions.csv
        };
        string path = null;
        foreach (var cand in candidates) if (File.Exists(cand)) { path = cand; break; }
        fileExists = path != null;
        if (path == null) return rows;

        string[] all;
        try { all = File.ReadAllLines(path, Encoding.UTF8); }
        catch { return rows; }
        if (all.Length < 2) return rows;

        var h = ParseCsvLine(all[0]);
        int iImg = IndexOf(h, "image_name");
        int iUsr = IndexOf(h, "user_id");
        int iMen = IndexOf(h, "lesion_mention");
        int iAbn = IndexOf(h, "abnormality");
        int iCer = IndexOf(h, "certainty");
        int iSes = IndexOf(h, "session_time");
        int iWal = IndexOf(h, "wall_time");
        if (iImg < 0) return rows;

        for (int i = 1; i < all.Length; i++)
        {
            if (string.IsNullOrWhiteSpace(all[i])) continue;
            var f = ParseCsvLine(all[i]);
            if (iImg >= f.Length) continue;
            if (!string.Equals(f[iImg].Trim(), imageName, StringComparison.OrdinalIgnoreCase))
                continue;
            if (iUsr >= 0 && iUsr < f.Length && !string.IsNullOrEmpty(userID) &&
                !string.Equals(NormUser(f[iUsr]), NormUser(userID), StringComparison.OrdinalIgnoreCase))
                continue;
            string ses = Get(f, iSes);
            rows.Add(new Lesion
            {
                mention = Get(f, iMen),
                abnormality = Get(f, iAbn),
                certainty = Get(f, iCer),
                sessionTime = ses,
                wallTime = Get(f, iWal),
                start = ParseTime(ses),
            });
        }
        return rows;
    }

    static string Get(string[] f, int i) => (i >= 0 && i < f.Length) ? f[i] : "";

    static int IndexOf(string[] header, string name)
    {
        for (int i = 0; i < header.Length; i++)
            if (string.Equals(header[i].Trim().TrimStart('﻿'), name,
                              StringComparison.OrdinalIgnoreCase))
                return i;
        return -1;
    }

    static string[] ParseCsvLine(string line)
    {
        var res = new List<string>();
        var sb = new StringBuilder();
        bool q = false;
        for (int i = 0; i < line.Length; i++)
        {
            char c = line[i];
            if (q)
            {
                if (c == '"')
                {
                    if (i + 1 < line.Length && line[i + 1] == '"') { sb.Append('"'); i++; }
                    else q = false;
                }
                else sb.Append(c);
            }
            else
            {
                if (c == '"') q = true;
                else if (c == ',') { res.Add(sb.ToString()); sb.Clear(); }
                else sb.Append(c);
            }
        }
        res.Add(sb.ToString());
        return res.ToArray();
    }
}

// Minimal JSON reader (objects -> Dictionary<string,object>, arrays -> List<object>,
// strings -> string; numbers/bools/null returned as raw strings). Enough to read
// ontology_EN_PT.json, which has arbitrary top-level keys JsonUtility can't handle.
static class MiniJson
{
    public static object Parse(string text)
    {
        int i = 0;
        return ParseValue(text, ref i);
    }

    static void SkipWs(string s, ref int i) { while (i < s.Length && char.IsWhiteSpace(s[i])) i++; }

    static object ParseValue(string s, ref int i)
    {
        SkipWs(s, ref i);
        if (i >= s.Length) return null;
        char c = s[i];
        if (c == '{') return ParseObject(s, ref i);
        if (c == '[') return ParseArray(s, ref i);
        if (c == '"') return ParseString(s, ref i);
        int start = i;
        while (i < s.Length && ",]}".IndexOf(s[i]) < 0 && !char.IsWhiteSpace(s[i])) i++;
        return s.Substring(start, i - start);   // number/true/false/null as raw text
    }

    static Dictionary<string, object> ParseObject(string s, ref int i)
    {
        var d = new Dictionary<string, object>();
        i++; SkipWs(s, ref i);
        if (i < s.Length && s[i] == '}') { i++; return d; }
        while (i < s.Length)
        {
            SkipWs(s, ref i);
            string k = ParseString(s, ref i);
            SkipWs(s, ref i);
            if (i < s.Length && s[i] == ':') i++;
            object v = ParseValue(s, ref i);
            d[k] = v;
            SkipWs(s, ref i);
            if (i < s.Length && s[i] == ',') { i++; continue; }
            if (i < s.Length && s[i] == '}') { i++; break; }
            break;
        }
        return d;
    }

    static List<object> ParseArray(string s, ref int i)
    {
        var a = new List<object>();
        i++; SkipWs(s, ref i);
        if (i < s.Length && s[i] == ']') { i++; return a; }
        while (i < s.Length)
        {
            a.Add(ParseValue(s, ref i));
            SkipWs(s, ref i);
            if (i < s.Length && s[i] == ',') { i++; continue; }
            if (i < s.Length && s[i] == ']') { i++; break; }
            break;
        }
        return a;
    }

    static string ParseString(string s, ref int i)
    {
        SkipWs(s, ref i);
        if (i >= s.Length || s[i] != '"') return "";
        i++;
        var sb = new StringBuilder();
        while (i < s.Length)
        {
            char c = s[i++];
            if (c == '\\' && i < s.Length)
            {
                char e = s[i++];
                switch (e)
                {
                    case 'n': sb.Append('\n'); break;
                    case 't': sb.Append('\t'); break;
                    case 'r': sb.Append('\r'); break;
                    case '"': sb.Append('"'); break;
                    case '\\': sb.Append('\\'); break;
                    case '/': sb.Append('/'); break;
                    case 'u':
                        if (i + 4 <= s.Length)
                        {
                            int code = System.Convert.ToInt32(s.Substring(i, 4), 16);
                            sb.Append((char)code); i += 4;
                        }
                        break;
                    default: sb.Append(e); break;
                }
            }
            else if (c == '"') break;
            else sb.Append(c);
        }
        return sb.ToString();
    }
}