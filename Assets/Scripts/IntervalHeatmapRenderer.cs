using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using UnityEngine;
using UnityEngine.UI;

/// <summary>
/// Builds a gaze heatmap for a TIME INTERVAL and shows it on a RawImage.
/// Reads the participant's <UserID>_<...>_gaze.csv from the CSVLoggers folder,
/// keeps the rows of the current image, and for each lesion renders only the
/// gaze samples whose SessionTime falls in [start, end] (e.g. 1.5 s around the
/// lesion). Sample density = fixation, so no explicit fixation detection needed.
///
/// Usage (driven by LesionOverviewPanel):
///   Load(userID, imageName);          // once, when the overview opens
///   Render(startSession, endSession); // per lesion
///   Clear();                          // when no valid interval
///
/// Gaze CSV columns used: SessionTime, ImageName,
///   "EyeGazeX (normalized)", "EyeGazeY (normalized)"  (0..1).
/// </summary>
public class IntervalHeatmapRenderer : MonoBehaviour
{
    [Header("Output")]
    public RawImage targetImage;             // the Heatmap RawImage on the overview

    [Header("Gaze source")]
    [Tooltip("Folder with the *_gaze.csv files. Empty = <projectRoot or persistentDataPath>/CSVLoggers.")]
    public string gazeFolder = "";
    public string gazeSuffix = "_gaze.csv";
    [Tooltip("ON = use the calibration-corrected gaze columns; OFF = use the plain normalized columns. " +
             "Both are already 0..1 on the image.")]
    public bool useCorrectedGaze = false;

    [Header("Heatmap")]
    public int resolution = 256;             // texture size (square)
    [Tooltip("Gaussian radius as a fraction of the image (0.03 ≈ a small blob).")]
    public float sigmaNormalized = 0.03f;
    public bool flipY = true;                // gaze Y 0=bottom vs texture row 0=bottom
    [Range(0f, 1f)] public float maxAlpha = 0.85f;
    [Tooltip("Leave OFF to use the built-in medical_gaze colormap. Turn ON only to use the custom 'Heat Gradient' below.")]
    public bool useCustomColormap = false;
    [Tooltip("Custom colour ramp (low->high), used ONLY when 'Use Custom Colormap' is ON. A plain white gradient will wash the image white.")]
    public Gradient heatGradient;

    [Header("Fixations (REFLACX-style, I-DT)")]
    [Tooltip("ON = build the heatmap from detected FIXATIONS (dispersion-threshold I-DT, like generate_fixations.py). OFF = raw gaze density.")]
    public bool useFixations = true;
    [Tooltip("I-DT dispersion threshold in degrees of visual angle (typical 0.5–1.0).")]
    public float dispThresholdDeg = 1.0f;
    [Tooltip("Visual angle (deg) spanned by the full image frame (~27–38). Converts the dispersion threshold to normalized units.")]
    public float degPerFrame = 35.0f;
    [Tooltip("Drop fixations shorter than this (ms).")]
    public float minFixationMs = 100f;
    [Tooltip("Bridge gaps/losses up to this (ms) within one fixation.")]
    public float maxBlinkMs = 100f;
    [Tooltip("Weight each fixation's blob by its dwell time (longer fixation = hotter).")]
    public bool weightByDuration = true;

    struct GP { public float t, x, y; }
    struct Fix { public float x, y, w; }   // detected fixation: mean position + weight

    // public fixation record (for export): mean position (0..1), dwell time, start/end
    public struct FixationInfo { public float x, y, duration, tStart, tEnd; public int samples; }
    readonly List<GP> _points = new List<GP>();   // cached points of the current image
    Texture2D _tex;

    // ---------------------------------------------------------------- API
    /// <summary>Load and cache the gaze points of one image for the session.</summary>
    public void Load(string userID, string imageName)
    {
        _points.Clear();
        string path = FindGazeFile(userID);
        if (path == null) return;

        string[] lines;
        try { lines = File.ReadAllLines(path); }
        catch { return; }
        if (lines.Length < 2) return;

        // columns: "EyeGazeX (normalized)" / "EyeGazeY (normalized)" (or (corrected)),
        // NOT the raw "EyeGazeX" world column. Both wanted columns are 0..1 on the image.
        string tag = useCorrectedGaze ? "corrected" : "normalized";
        var h = Split(lines[0]);
        int iSes = Find(h, "SessionTime");
        int iImg = Find(h, "ImageName");
        int iX = FindBoth(h, "EyeGazeX", tag);
        int iY = FindBoth(h, "EyeGazeY", tag);
        if (iX < 0) iX = FindBoth(h, "EyeGazeX", "normalized");   // fallback
        if (iY < 0) iY = FindBoth(h, "EyeGazeY", "normalized");
        if (iSes < 0 || iImg < 0 || iX < 0 || iY < 0) return;

        for (int i = 1; i < lines.Length; i++)
        {
            var c = Split(lines[i]);
            if (iImg >= c.Length || iX >= c.Length || iY >= c.Length || iSes >= c.Length) continue;
            if (!string.Equals(c[iImg].Trim(), imageName, StringComparison.OrdinalIgnoreCase)) continue;
            if (!TryF(c[iSes], out float t)) continue;
            if (!TryF(c[iX], out float x) || !TryF(c[iY], out float y)) continue;
            _points.Add(new GP { t = t, x = x, y = y });
        }
    }

    /// <summary>Render the heatmap of the samples in [start, end] onto the RawImage.</summary>
    public void Render(float start, float end)
    {
        if (_points.Count == 0) { Clear(); return; }

        int R = Mathf.Max(8, resolution);
        var accum = new float[R * R];
        float sigma = Mathf.Max(1f, sigmaNormalized * R);
        int rad = Mathf.CeilToInt(sigma * 3f);
        float twoSigma2 = 2f * sigma * sigma;

        // gaze samples in [start, end], in time order
        var interval = new List<GP>();
        foreach (var p in _points)
            if (p.t >= start && p.t <= end) interval.Add(p);
        interval.Sort((a, b) => a.t.CompareTo(b.t));

        // FIXATIONS (I-DT) or raw gaze density
        List<Fix> blobs = useFixations ? DetectFixationsIDT(interval) : AsRaw(interval);
        if (blobs.Count == 0) { Clear(); return; }

        foreach (var f in blobs)
        {
            float fx = Mathf.Clamp01(f.x) * (R - 1);
            float fy = (flipY ? (1f - Mathf.Clamp01(f.y)) : Mathf.Clamp01(f.y)) * (R - 1);
            int cx = Mathf.RoundToInt(fx), cy = Mathf.RoundToInt(fy);

            int x0 = Mathf.Max(0, cx - rad), x1 = Mathf.Min(R - 1, cx + rad);
            int y0 = Mathf.Max(0, cy - rad), y1 = Mathf.Min(R - 1, cy + rad);
            for (int y = y0; y <= y1; y++)
            {
                float dy = y - fy;
                for (int x = x0; x <= x1; x++)
                {
                    float dx = x - fx;
                    accum[y * R + x] += f.w * Mathf.Exp(-(dx * dx + dy * dy) / twoSigma2);
                }
            }
        }

        float max = 0f;
        for (int i = 0; i < accum.Length; i++) if (accum[i] > max) max = accum[i];
        if (max <= 0f) { Clear(); return; }

        EnsureTexture(R);
        var px = new Color32[R * R];
        for (int i = 0; i < accum.Length; i++)
            px[i] = Colorize(accum[i] / max);
        _tex.SetPixels32(px);
        _tex.Apply(false);

        if (targetImage)
        {
            targetImage.texture = _tex;
            targetImage.color = Color.white;
            targetImage.enabled = true;
        }
    }

    public void Clear()
    {
        if (targetImage) targetImage.enabled = false;
    }

    // ---------------------------------------------------------------- fixations
    // Dispersion-threshold identification (Salvucci & Goldberg I-DT), ported from
    // generate_fixations.py: a window is a fixation while its spatial dispersion
    // (xmax-xmin)+(ymax-ymin) stays below disp_thresh_deg/deg_per_frame (normalized
    // units). The window grows until dispersion is exceeded; runs shorter than
    // min_fix_ms are dropped; a time gap > max_blink_ms breaks the fixation. Each
    // run becomes one blob at its mean position, weighted by dwell time if asked.
    List<Fix> DetectFixationsIDT(List<GP> pts)
    {
        var fixations = new List<Fix>();
        int n = pts.Count;
        if (n == 0) return fixations;

        float thr = (degPerFrame > 1e-6f) ? dispThresholdDeg / degPerFrame : dispThresholdDeg;
        float minS = minFixationMs / 1000f;
        float maxGapS = maxBlinkMs / 1000f;

        int i = 0;
        while (i < n)
        {
            int j = i;
            while (j + 1 < n)
            {
                int k = j + 1;
                if (pts[k].t - pts[j].t > maxGapS) break;   // loss/blink -> break the run

                float minX = float.MaxValue, maxX = float.MinValue;
                float minY = float.MaxValue, maxY = float.MinValue;
                for (int m = i; m <= k; m++)
                {
                    float x = pts[m].x, y = pts[m].y;
                    if (x < minX) minX = x; if (x > maxX) maxX = x;
                    if (y < minY) minY = y; if (y > maxY) maxY = y;
                }
                float disp = (maxX - minX) + (maxY - minY);
                if (disp <= thr) j = k;
                else break;
            }

            float dur = pts[j].t - pts[i].t;
            if (dur >= minS)
            {
                float sx = 0f, sy = 0f; int c = j - i + 1;
                for (int m = i; m <= j; m++) { sx += pts[m].x; sy += pts[m].y; }
                fixations.Add(new Fix { x = sx / c, y = sy / c, w = weightByDuration ? Mathf.Max(dur, minS) : 1f });
                i = j + 1;
            }
            else i++;
        }
        return fixations;
    }

    // Public: the fixations detected in [start, end], for export. Uses the same I-DT
    // detection as the heatmap (or, if useFixations is OFF, one record per raw sample).
    public List<FixationInfo> DetectFixations(float start, float end)
    {
        var interval = new List<GP>();
        foreach (var p in _points)
            if (p.t >= start && p.t <= end) interval.Add(p);
        interval.Sort((a, b) => a.t.CompareTo(b.t));

        var outList = new List<FixationInfo>();
        if (!useFixations)
        {
            foreach (var p in interval)
                outList.Add(new FixationInfo { x = p.x, y = p.y, duration = 0f, tStart = p.t, tEnd = p.t, samples = 1 });
            return outList;
        }

        int n = interval.Count;
        if (n == 0) return outList;
        float thr = (degPerFrame > 1e-6f) ? dispThresholdDeg / degPerFrame : dispThresholdDeg;
        float minS = minFixationMs / 1000f;
        float maxGapS = maxBlinkMs / 1000f;

        int i = 0;
        while (i < n)
        {
            int j = i;
            while (j + 1 < n)
            {
                int k = j + 1;
                if (interval[k].t - interval[j].t > maxGapS) break;
                float minX = float.MaxValue, maxX = float.MinValue, minY = float.MaxValue, maxY = float.MinValue;
                for (int m = i; m <= k; m++)
                {
                    float x = interval[m].x, y = interval[m].y;
                    if (x < minX) minX = x; if (x > maxX) maxX = x;
                    if (y < minY) minY = y; if (y > maxY) maxY = y;
                }
                if ((maxX - minX) + (maxY - minY) <= thr) j = k; else break;
            }
            float dur = interval[j].t - interval[i].t;
            if (dur >= minS)
            {
                float sx = 0f, sy = 0f; int c = j - i + 1;
                for (int m = i; m <= j; m++) { sx += interval[m].x; sy += interval[m].y; }
                outList.Add(new FixationInfo
                {
                    x = sx / c,
                    y = sy / c,
                    duration = dur,
                    tStart = interval[i].t,
                    tEnd = interval[j].t,
                    samples = c
                });
                i = j + 1;
            }
            else i++;
        }
        return outList;
    }

    // raw gaze density fallback: every sample is a weight-1 blob
    List<Fix> AsRaw(List<GP> pts)
    {
        var list = new List<Fix>(pts.Count);
        foreach (var p in pts) list.Add(new Fix { x = p.x, y = p.y, w = 1f });
        return list;
    }

    // ---------------------------------------------------------------- internals
    void EnsureTexture(int R)
    {
        if (_tex == null || _tex.width != R)
        {
            _tex = new Texture2D(R, R, TextureFormat.RGBA32, false) { wrapMode = TextureWrapMode.Clamp };
            _tex.filterMode = FilterMode.Bilinear;
        }
    }

    // "medical_gaze" colormap (same stops as the Python heatmap script):
    // transparent dark-blue -> blue -> cyan -> green -> yellow -> red, alpha rising.
    static readonly float[] _mgPos = { 0.00f, 0.10f, 0.30f, 0.55f, 0.75f, 1.00f };
    static readonly Color[] _mgCol = {
        new Color(0.00f, 0.00f, 0.50f, 0.00f),
        new Color(0.00f, 0.20f, 0.80f, 0.55f),
        new Color(0.00f, 0.70f, 0.90f, 0.65f),
        new Color(0.10f, 0.90f, 0.20f, 0.75f),
        new Color(1.00f, 1.00f, 0.00f, 0.85f),
        new Color(1.00f, 0.00f, 0.00f, 0.95f),
    };

    static Color MedicalGaze(float v)
    {
        v = Mathf.Clamp01(v);
        for (int i = 1; i < _mgPos.Length; i++)
            if (v <= _mgPos[i])
            {
                float t = (v - _mgPos[i - 1]) / (_mgPos[i] - _mgPos[i - 1]);
                return Color.Lerp(_mgCol[i - 1], _mgCol[i], t);
            }
        return _mgCol[_mgCol.Length - 1];
    }

    Color32 Colorize(float v)        // v in [0,1]
    {
        v = Mathf.Clamp01(v);
        // background (no / almost no gaze density) is ALWAYS transparent,
        // so an opaque colormap (e.g. a plain white Gradient) can't paint the
        // whole quad white over the CXR.
        if (v <= 0.02f) return new Color32(0, 0, 0, 0);
        Color c; float a;
        if (useCustomColormap && heatGradient != null && heatGradient.colorKeys.Length > 0)
        {
            c = heatGradient.Evaluate(v);
            // density drives opacity even if the gradient's own alpha is flat
            a = ((heatGradient.alphaKeys.Length > 1) ? c.a : 1f) * v * maxAlpha;
        }
        else
        {
            c = MedicalGaze(v);          // default: match the Python medical_gaze look
            a = c.a * (maxAlpha / 0.95f); // scale by maxAlpha (0.95 = the ramp's top alpha)
        }
        a = Mathf.Clamp01(a);
        return new Color32((byte)(c.r * 255), (byte)(c.g * 255), (byte)(c.b * 255), (byte)(a * 255));
    }

    string FolderPath() =>
        !string.IsNullOrEmpty(gazeFolder) ? gazeFolder :
#if UNITY_ANDROID && !UNITY_EDITOR
        Path.Combine(Application.persistentDataPath, "CSVLoggers");
#else
        Path.Combine(Path.GetFullPath(Path.Combine(Application.dataPath, "..")), "CSVLoggers");
#endif

    // the most recent <userID>_*_gaze.csv in the folder
    string FindGazeFile(string userID)
    {
        try
        {
            string folder = FolderPath();
            if (!Directory.Exists(folder)) return null;
            string best = null; DateTime bestT = DateTime.MinValue;
            foreach (var f in Directory.GetFiles(folder, "*" + gazeSuffix))
            {
                string n = Path.GetFileName(f);
                string firstTok = n.Split('_')[0];
                if (!string.IsNullOrEmpty(userID) &&
                    !string.Equals(NormUser(firstTok), NormUser(userID), StringComparison.OrdinalIgnoreCase))
                    continue;
                var t = File.GetLastWriteTime(f);
                if (t > bestT) { bestT = t; best = f; }
            }
            return best;
        }
        catch { return null; }
    }

    // "4" and "User4" compare equal
    static string NormUser(string s)
    {
        s = (s ?? "").Trim();
        return s.StartsWith("User", StringComparison.OrdinalIgnoreCase) ? s.Substring(4) : s;
    }

    static int Find(string[] header, string contains)
    {
        for (int i = 0; i < header.Length; i++)
            if (header[i].Trim().IndexOf(contains, StringComparison.OrdinalIgnoreCase) >= 0)
                return i;
        return -1;
    }

    // a header cell that contains BOTH substrings, e.g. "EyeGazeX" AND "normalized"
    static int FindBoth(string[] header, string a, string b)
    {
        for (int i = 0; i < header.Length; i++)
        {
            string hcell = header[i].Trim();
            if (hcell.IndexOf(a, StringComparison.OrdinalIgnoreCase) >= 0 &&
                hcell.IndexOf(b, StringComparison.OrdinalIgnoreCase) >= 0)
                return i;
        }
        return -1;
    }

    static bool TryF(string s, out float v) =>
        float.TryParse(s.Trim(), NumberStyles.Float, CultureInfo.InvariantCulture, out v);

    static string[] Split(string line) => line.Split(',');   // gaze CSV has no quoted commas
}