using Oculus.Interaction.Samples;
using System;
using System.Collections;
using System.Collections.Generic;
using UnityEngine;
using UnityEngine.EventSystems;
using UnityEngine.InputSystem;
using UnityEngine.SceneManagement;
using UnityEngine.UIElements;

public class UIManager : MonoBehaviour
{
    public static UIManager Instance { get; private set; }

    [Header("UI Canvases — assign in order of flow")]
    public GameObject homeCanvas;
    public GameObject startCalibrationCanvas;
    public GameObject calibrationForwardCanvas;
    public GameObject calibrationBackwardCanvas;
    public GameObject calibrationResultsCanvas;
    public GameObject rxRayImageCanvas;
    public GameObject pauseBeforeChangingAnchorsCanvas;
    public GameObject trialResultsScreenCanvas;
    public GameObject nextImageConfirmation;
    public GameObject analysisConcludedConfirmation;
    public GameObject ellipsesLegend;
    public EyeTrackingDisc eyeTrackingDisc;
    public GazeHeatmap gazeHeatmap;
    public SpeechRecognitionTestAnalysisPhase speechRecognition;
    public LesionOverviewPanel lesionOverview;   // lesion overview between annotation and next image
    public CSVLogger trialManager;               // for the userID

    [Header("RX-Ray — drag the 'Images' GameObject here")]
    public Transform rxRayImagesParent;

    [Header("Settings")]
    public float fadeDuration = 0.4f;
    public int imagesBetweenPause = 3;
    public bool pauseBetweenModalities;

    // -------------------------------------------------------
    // ANALYSIS TIMER (NEW)
    // -------------------------------------------------------
    [Header("Analysis Timer")]
    [Tooltip("Enable the countdown that limits the analysis (search) phase of each image.")]
    public bool useAnalysisTimer = true;

    [Tooltip("Length of the analysis phase, in seconds. Protocol default: 120 s (2 minutes).")]
    public float analysisTimeLimit = 120f;

    /// <summary>Raised when the analysis phase of an image ends.
    /// (imageIndex, secondsSpent, endedByTimeout)</summary>
    public event Action<int, float, bool> OnAnalysisPhaseEnded;

    private float analysisTimeRemaining;
    private bool analysisTimerRunning;
    private float analysisElapsed;          // accumulated search time for the current image
    private bool analysisTimerExpired;      // guards against double-firing on the same image

    [Header("Managers")]
    public CanvasHeadsetAligner calibrationManager;

    public GameObject analysisText;
    public GameObject diagnosisText;
    public GameObject headCalibrationText;
    public GameObject eyeCalibrationEndText;
    public GameObject eyeCalibrationStartText;

    public GameObject eyeCalibrationCanvas;
    public GameObject headCalibrationCanvas;

    [Tooltip("Overview Instruction GameObject (holds all its content). Forwarded to the LesionOverviewPanel, " +
             "shown only on the distance-calibration image and after 'Detecting…'.")]
    public GameObject overviewInstruction;

    private GameObject[] panels;
    private int currentIndex = 0;
    private bool isTransitioning = false;

    // RX-Ray image cycling
    private List<GameObject> shuffledImages = new List<GameObject>();
    private Dictionary<GameObject, Sprite> _originalSprites = new Dictionary<GameObject, Sprite>();  // unpainted CXR
    private int currentImageIndex = 0;
    private bool isOnRxRayScreen = false;
    private bool isOnPauseScreen = false;
    private bool isOnConfirmationScreen = false;
    private int imagesShownSinceLastPause = 0;
    private bool isOnAnalysisConfirmationScreen = false;
    public bool isOnEllipseScreen = false;
    public bool isOnLesionOverviewScreen = false;   // lesion overview screen is up
    [Tooltip("ON = show the lesion overview panel between annotation and the next image. " +
             "OFF = skip it and go straight to the next image's analysis.")]
    public bool showLesionOverview = true;
    public bool isCalibrating = false;              // distance calibration up -> do NOT log gaze
    private bool _distanceCalReady = false;         // require a right-button RELEASE before confirming distance

    // true on either confirmation screen -> do NOT log gaze
    public bool IsOnConfirmation => isOnConfirmationScreen || isOnAnalysisConfirmationScreen;
    private bool isOnCalibrationImage = false;      // the first image (distance-calib image): show instruction texts

    public bool training;

    private bool firstImageShown = false;

    public Transform vrCursorRect;
    private GameObject vrCursorInstance;
    private Camera mainCamera;

    private EyeCalibration eyeCalibration;

    private float rxRayZMin = 1f;
    private float rxRayZScrollSpeed = 120f;
    private float newZ = 1.5f;

    private bool eyeCalibrationFinish = false;
    private bool isOnEyeCalibrationStartScreen = false;
    private bool isOnEyeCalibrationEndScreen = false;

    private bool firstImageDone = false;


    // -------------------------------------------------------
    // Lifecycle
    // -------------------------------------------------------

    private void Awake()
    {
        if (Instance != null && Instance != this) { Destroy(gameObject); return; }
        Instance = this;

        mainCamera = Camera.main;
    }

    private void Start()
    {
        var test = FindAnyObjectByType<EventSystem>();
        panels = new GameObject[]
        {
            homeCanvas,                         // 0
            //startCalibrationCanvas,             // 1
            //calibrationForwardCanvas,           // 2
            //calibrationBackwardCanvas,          // 3
            //calibrationResultsCanvas,           // 4
            rxRayImageCanvas,                   // 5
            pauseBeforeChangingAnchorsCanvas,   // 6
            nextImageConfirmation,              // 7
            analysisConcludedConfirmation,
            trialResultsScreenCanvas            // 8
        };

        HideAll();
        panels[0].SetActive(true);
        currentIndex = 0;
        vrCursorRect.gameObject.SetActive(false);

        eyeCalibration = FindFirstObjectByType<EyeCalibration>();
        if (training)
        {
            diagnosisText.SetActive(false);
            analysisText.SetActive(false);
            headCalibrationText.SetActive(false);
            eyeCalibrationEndText.SetActive(false);
            eyeCalibrationStartText.SetActive(false);
        }

        gazeHeatmap?.SetVisible(false);
    }

    private void Update()
    {
        if (Mouse.current == null) return;
        if (isTransitioning) return;

        // Countdown ticks only while the participant is actually in the analysis phase.
        TickAnalysisTimer();
        if (isTransitioning) return;   // the timer may have just fired and started a transition

        // The eye-tracking disc (the "Circle") is active ONLY while looking at the red balls
        // (eye calibration) or during the analysis phase; hidden everywhere else (distance
        // calibration, ellipses, confirmations, overview, pause, menus). The disc itself
        // handles the per-frame visibility (raycast); we only gate the phase here.
        if (eyeTrackingDisc != null)
        {
            bool discActive =
                isOnRxRayScreen && !isOnEllipseScreen && !isCalibrating
                && !isOnConfirmationScreen && !isOnAnalysisConfirmationScreen
                && !isOnPauseScreen && !isOnLesionOverviewScreen
                && !isOnEyeCalibrationStartScreen && !isOnEyeCalibrationEndScreen;
            // during eye calibration the gaze is on the red balls, not the CXR image,
            // so let the disc follow any surface it hits.
            eyeTrackingDisc.followAnySurface = discActive && eyeCalibration != null && !eyeCalibration.finished;
            eyeTrackingDisc.SetActive(discActive);
        }

        bool rightPressed = Mouse.current.rightButton.wasPressedThisFrame;
        bool leftPressed = Mouse.current.leftButton.wasPressedThisFrame;

        if (isOnEyeCalibrationStartScreen)
        {
            leftPressed = false;   // ignore left-click while the Start instruction is up
            if (training)
            {
                analysisText.SetActive(false);
                diagnosisText.SetActive(false);
                headCalibrationText.SetActive(false);
            }
            if (rightPressed)
            {
                eyeCalibration?.SetCalibrationVisible(true);
                isOnEyeCalibrationStartScreen = false;
                eyeCalibrationStartText.SetActive(false);
                eyeTrackingDisc?.SetActive(true);                       // start calibration/gaze
                //gazeHeatmap?.SetVisible(true);
                StartAnalysisTimer();
            }
            return;   // block all other screens while the intro is up
        }

        if (isOnEyeCalibrationEndScreen)
        {
            leftPressed = false;                     // ignore left-click while end text is up
            if (rightPressed)
            {
                isOnEyeCalibrationEndScreen = false;
                eyeCalibrationEndText.SetActive(false);
                EndAnalysisTimer(false);
                EnterDistanceCalibration();          // eye cal done -> distance cal (no gaze logging)
            }
            return;                                  // block everything else while end text is up
        }

        // Distance-calibration phase: HeadCalibrationManager handles the head-move + click.
        // Block the analysis/ellipse handling and keep the distance instruction up.
        if (isCalibrating)
        {
            if (training)
            {
                if (headCalibrationText) headCalibrationText.SetActive(true);
                if (analysisText) analysisText.SetActive(false);
                if (diagnosisText) diagnosisText.SetActive(false);
            }
            // LEFT measures the distance (HeadCalibrationManager) and stays here;
            // RIGHT confirms and moves on to the analysis phase — but only after the
            // right button has been RELEASED once, so the click that opened this phase
            // can't carry straight through into the analysis.
            if (!Mouse.current.rightButton.isPressed) _distanceCalReady = true;
            if (_distanceCalReady && rightPressed) FinishDistanceCalibration();
            return;
        }

        // Lesion overview between the annotation confirmation and the next image.
        if (isOnLesionOverviewScreen)
        {
            if (rightPressed) lesionOverview.HandleRightButton();
            else if (leftPressed) lesionOverview.HandleLeftButton();
            return;                                  // block everything else while the overview is up
        }

        // Block right-click while eye calibration is still running
        if (eyeCalibration != null && !eyeCalibration.finished && eyeCalibration.imageRXRay.activeSelf)
            rightPressed = false;

        if (isOnEllipseScreen)
            UpdateVRCursor();

        if (isOnConfirmationScreen)
        {
            if (training)
            {
                diagnosisText.SetActive(false);
                analysisText.SetActive(false);
                headCalibrationText.SetActive(false);
            }
            if (rightPressed)
            {
                isOnEllipseScreen = false;
                if (showLesionOverview) ShowLesionOverview();   // overview panel
                else ConfirmNextImage();                        // skip -> next image's analysis
            }
            else if (leftPressed) StartCoroutine(GoBackToEllipseRoutine());
        }
        else if (isOnAnalysisConfirmationScreen)
        {
            if (training)
            {
                diagnosisText.SetActive(false);
                analysisText.SetActive(false);
                headCalibrationText.SetActive(false);
            }
            if (rightPressed) { UpdateRxRayCanvasZ(calibrationManager.distanceFromHead); newZ = calibrationManager.distanceFromHead; isOnEllipseScreen = true; GoBackToPrevImage(); }
            else if (leftPressed) { isOnEllipseScreen = false; GoBackToPrevImage(); }
        }
        else if (isOnRxRayScreen && isOnEllipseScreen)
        {
            if (training)
            {
                diagnosisText.SetActive(isOnCalibrationImage);   // annotation instruction only on the calib image
                analysisText.SetActive(false);
                headCalibrationText.SetActive(false);
            }
            float scroll = Mouse.current.scroll.ReadValue().y;
            if (scroll != 0f)
            {
                newZ += scroll * rxRayZScrollSpeed;
                newZ = Mathf.Clamp(newZ, rxRayZMin, calibrationManager.distanceFromHead);
                UpdateRxRayCanvasZ(newZ);
            }

            if (rightPressed)
            {
                vrCursorRect.gameObject.SetActive(false);
                StartCoroutine(FadeToConfirmation());
                UpdateRxRayCanvasZ(calibrationManager.distanceFromHead);
            }

        }
        else if (isOnRxRayScreen && !isOnEllipseScreen)
        {
            // Calibration just finished -> show end text and PAUSE (image 1 only).
            if (training && eyeCalibration != null && eyeCalibration.finished && !eyeCalibrationFinish)
            {
                eyeCalibrationFinish = true;
                isOnEyeCalibrationEndScreen = true;
                eyeCalibrationEndText.SetActive(true);
                analysisText.SetActive(false);
                headCalibrationText.SetActive(false);
                return;
            }

            if (training)
            {
                // "Analysis Instruction" only on the distance-calibration image.
                analysisText.SetActive(isOnCalibrationImage && !eyeCalibrationCanvas.activeSelf);
                headCalibrationText.SetActive(false);   // head text belongs to the distance phase only
                diagnosisText.SetActive(false);
            }

            if (rightPressed)
            {
                EndAnalysisTimer(false);
                ShowNextImage();
            }
        }
        else if (isOnPauseScreen)
        {
            if (training)
            {
                headCalibrationText.SetActive(false);
                diagnosisText.SetActive(false);
                analysisText.SetActive(false);
                eyeCalibrationEndText.SetActive(false);
            }
            if (rightPressed) StartCoroutine(ResumeFromPause());
        }
        else
        {
            if (training)
            {
                headCalibrationText.SetActive(false);
                diagnosisText.SetActive(false);
                analysisText.SetActive(false);
                eyeCalibrationEndText.SetActive(false);
            }
            if (rightPressed) GoToNext();
        }
    }

    // -------------------------------------------------------
    // Analysis Timer (NEW)
    // -------------------------------------------------------

    /// <summary>Starts (or resumes) the analysis countdown for the current image.</summary>
    /// <param name="reset">true = fresh image, restart at analysisTimeLimit;
    /// false = participant returned to the same image, keep the remaining time.</param>
    private void StartAnalysisTimer(bool reset = true)
    {
        if (!useAnalysisTimer) return;

        if (reset)
        {
            analysisTimeRemaining = analysisTimeLimit;
            analysisElapsed = 0f;
            analysisTimerExpired = false;
        }

        if (analysisTimerExpired) return;

        analysisTimerRunning = true;
    }

    /// <summary>Pauses the countdown without closing the phase (fades, confirmations, pauses).
    /// The countdown is silent and invisible to the participant — nothing is displayed at any point.</summary>
    private void PauseAnalysisTimer()
    {
        analysisTimerRunning = false;
    }

    /// <summary>Closes the analysis phase for the current image and reports the search time.</summary>
    private void EndAnalysisTimer(bool byTimeout)
    {
        if (!analysisTimerRunning && !byTimeout && analysisElapsed <= 0f) return;

        analysisTimerRunning = false;

        OnAnalysisPhaseEnded?.Invoke(currentImageIndex, analysisElapsed, byTimeout);
        Debug.Log($"RX-Ray: analysis phase of image {currentImageIndex + 1} ended after " +
                  $"{analysisElapsed:F2}s ({(byTimeout ? "TIMER EXPIRED" : "participant right-click")}).");
    }

    private void TickAnalysisTimer()
    {
        if (!useAnalysisTimer || !analysisTimerRunning) return;

        // Only count while genuinely in the analysis phase of an image.
        if (!isOnRxRayScreen || isOnEllipseScreen || isOnConfirmationScreen || isOnAnalysisConfirmationScreen || isOnPauseScreen)
            return;

        // Do not count while eye-tracking calibration is still running on the RX-Ray canvas.
        if (eyeCalibration != null && !eyeCalibration.finished && eyeCalibration.imageRXRay != null && eyeCalibration.imageRXRay.activeSelf)
            return;

        analysisTimeRemaining -= Time.deltaTime;
        analysisElapsed += Time.deltaTime;

        if (analysisTimeRemaining <= 0f)
        {
            analysisTimeRemaining = 0f;
            analysisTimerExpired = true;
            EndAnalysisTimer(true);
            StartCoroutine(AutoEnterEllipseRoutine());
        }
    }

    /// <summary>
    /// Timer expiry path: skip the "analysis concluded" confirmation and drop the participant
    /// straight into the annotation (ellipse) phase on the SAME image, with no fade, so the
    /// image never disappears and nothing is lost.
    /// </summary>
    private IEnumerator AutoEnterEllipseRoutine()
    {
        isTransitioning = true;

        eyeTrackingDisc?.SetActive(false);
        gazeHeatmap?.SetVisible(false);
        speechRecognition?.StopRecording();
        isOnEllipseScreen = true;
        isOnRxRayScreen = true;

        if (calibrationManager != null)
        {
            UpdateRxRayCanvasZ(calibrationManager.distanceFromHead);
            newZ = calibrationManager.distanceFromHead;
        }

        SetEllipsesLegend(true);

        Debug.Log($"RX-Ray: timer expired on image {currentImageIndex + 1} — auto-entering annotation phase.");

        yield return null;
        isTransitioning = false;
    }

    private void UpdateVRCursor()
    {
        if (vrCursorRect == null || mainCamera == null) return;

        Canvas canvas = rxRayImageCanvas.GetComponent<Canvas>();
        if (canvas == null) return;

        RectTransform canvasRect = canvas.GetComponent<RectTransform>();

        RectTransformUtility.ScreenPointToLocalPointInRectangle(
            canvasRect,
            Mouse.current.position.ReadValue(),
            canvas.worldCamera != null ? canvas.worldCamera : mainCamera,
            out Vector2 localPoint
        );

        // Convert local canvas point to world position, slightly in front of canvas
        Vector3 worldPoint = canvas.transform.TransformPoint(new Vector3(localPoint.x, localPoint.y, 0f));
        vrCursorRect.transform.position = worldPoint + canvas.transform.forward * -0.01f;
    }

    public void RefreshCurrentImagePosition()
    {
        if (rxRayImagesParent == null) return;

        foreach (Transform child in rxRayImagesParent)
        {
            if (!child.gameObject.activeInHierarchy) continue;

            SpriteRenderer sr = child.GetComponent<SpriteRenderer>();
            if (sr != null)
            {
                sr.enabled = false;
                sr.enabled = true;
            }
        }

        VRCursor cursor = FindFirstObjectByType<VRCursor>();
        cursor?.RefreshSquares();
    }

    public void UpdateRxRayCanvasZ(float distance)
    {
        if (rxRayImageCanvas == null || mainCamera == null) return;

        Transform cam = mainCamera.transform;
        Vector3 fwdFlat = new Vector3(cam.forward.x, 0f, cam.forward.z).normalized;

        // place it 'distance' in front of the head, keep its current height
        Vector3 target = cam.position + fwdFlat * distance;
        target.y = rxRayImageCanvas.transform.position.y;   // preserve vertical offset
        rxRayImageCanvas.transform.position = target;

        // keep it facing you so it never shows its mirrored back face
        rxRayImageCanvas.transform.rotation = Quaternion.LookRotation(fwdFlat, Vector3.up);

        // Refresh sprite bounds and cursor squares after move
        RefreshCurrentImagePosition();
    }

    /// <summary>Place any transform in front of the head at 'distance', facing the user,
    /// preserving its current height — same alignment as the RX-Ray / ellipse canvas.</summary>
    private void PlaceInFrontOfHead(Transform t, float distance)
    {
        if (t == null || mainCamera == null) return;
        Transform cam = mainCamera.transform;
        Vector3 fwdFlat = new Vector3(cam.forward.x, 0f, cam.forward.z).normalized;
        Vector3 target = cam.position + fwdFlat * distance;
        target.y = t.position.y;                                   // keep vertical offset
        t.position = target;
        t.rotation = Quaternion.LookRotation(fwdFlat, Vector3.up); // face the user
    }

    // -------------------------------------------------------
    // Screen Navigation
    // -------------------------------------------------------

    private void GoToNext()
    {
        if (currentIndex >= panels.Length - 1) return;
        int nextIndex = currentIndex + 1;
        bool enteringRxRay = panels[nextIndex] == rxRayImageCanvas;
        StartCoroutine(FadeTransition(panels[currentIndex], panels[nextIndex], enteringRxRay));
        currentIndex = nextIndex;
    }

    public void GoToHome() => JumpTo(0);
    public void GoToRXRayImage() => JumpTo(1);
    public void GoToPauseBeforeChangingAnchors() => JumpTo(2);
    public void GoToTrialResultsScreen() => JumpTo(3);

    private void JumpTo(int index)
    {
        if (isTransitioning || index == currentIndex) return;
        bool enteringRxRay = panels[index] == rxRayImageCanvas;
        StartCoroutine(FadeTransition(panels[currentIndex], panels[index], enteringRxRay));
        currentIndex = index;
    }

    // -------------------------------------------------------
    // RX-Ray Image Cycling
    // -------------------------------------------------------

    private string CurrentImageName() =>
        (currentImageIndex < shuffledImages.Count && shuffledImages[currentImageIndex] != null)
            ? shuffledImages[currentImageIndex].name : "unknown";

    // Capture the current image's ORIGINAL (unpainted) sprite the first time its
    // analysis starts. The images load their sprite only at analysis time, so we
    // can't capture at setup (it would be null -> white box in the overview). The
    // ContainsKey guard keeps the FIRST capture, before the VR painter replaces it.
    private void CaptureOriginalSprite()
    {
        if (currentImageIndex >= shuffledImages.Count) return;
        var go = shuffledImages[currentImageIndex];
        if (go == null || _originalSprites.ContainsKey(go)) return;
        var sr = go.GetComponent<SpriteRenderer>();
        if (sr != null && sr.sprite != null) _originalSprites[go] = sr.sprite;
    }

    private void SetupRxRayImages()
    {
        shuffledImages.Clear();

        if (rxRayImagesParent == null)
        {
            Debug.LogWarning("UIManager: rxRayImagesParent is not assigned!");
            return;
        }

        foreach (Transform child in rxRayImagesParent)
            shuffledImages.Add(child.gameObject);

        // originals are captured lazily at analysis start (CaptureOriginalSprite),
        // because the images may load their sprite only then.
        _originalSprites.Clear();

        if (training == false)
        {
            for (int i = shuffledImages.Count - 1; i > 0; i--)
            {
                int j = UnityEngine.Random.Range(0, i + 1);
                (shuffledImages[i], shuffledImages[j]) = (shuffledImages[j], shuffledImages[i]);
            }
        }

        foreach (var img in shuffledImages)
            img.SetActive(false);

        currentImageIndex = 0;
        imagesShownSinceLastPause = 0;

        if (shuffledImages.Count > 0)
        {
            shuffledImages[0].SetActive(true);
            GetOrAddCanvasGroup(shuffledImages[0]).alpha = 1f;
        }

        Debug.Log($"RX-Ray: {shuffledImages.Count} images ready.");
        firstImageShown = false;
        firstImageDone = false;
    }

    private void ShowNextImage()
    {
        if (shuffledImages.Count == 0) return;

        if (training && !firstImageShown)
        {
            firstImageShown = true;
            StartCoroutine(AdvanceImageDirectly());  // first image: skip all confirmations
        }
        else
            StartCoroutine(FadeToAnalysisConfirmation());  // all others: normal flow
    }

    // Eye calibration (first image) is done -> run the distance calibration NEXT,
    // without recording gaze. Your existing distance-calibration code shows its
    // canvas and handles forward/backward; just call FinishDistanceCalibration()
    // from its confirm (right-click on the results screen).
    public void EnterDistanceCalibration()
    {
        isCalibrating = true;                 // CSVLogger stops logging gaze here
        _distanceCalReady = false;            // must release the right button before confirming
        isOnRxRayScreen = false;              // not the analysis phase yet
        isOnEllipseScreen = false;
        eyeTrackingDisc?.SetActive(false);
        gazeHeatmap?.SetVisible(false);

        // keep the X-ray image visible so distance is set against the real image.
        // the eye-calibration image is shuffledImages[currentImageIndex]; the distance/
        // analysis image (996bc...) is the NEXT one.
        rxRayImageCanvas.SetActive(true);
        if (currentImageIndex < shuffledImages.Count && shuffledImages[currentImageIndex] != null)
            shuffledImages[currentImageIndex].SetActive(false);     // hide the eye-cal image
        int calibImg = currentImageIndex + 1;
        if (calibImg < shuffledImages.Count && shuffledImages[calibImg] != null)
        {
            shuffledImages[calibImg].SetActive(true);
            GetOrAddCanvasGroup(shuffledImages[calibImg]).alpha = 1f;
        }
        if (calibrationManager != null)
            UpdateRxRayCanvasZ(calibrationManager.distanceFromHead);

        // instruction text: "Head calibration instruction" ON during distance calibration
        // (the Head Calibration Canvas itself is managed on your side)
        if (headCalibrationText) headCalibrationText.SetActive(true);
        if (analysisText) analysisText.SetActive(false);
        if (diagnosisText) diagnosisText.SetActive(false);

        // start the distance-collection system (HeadCalibrationManager measures on a
        // left-click while isCalibrating; see its Update).
        if (startCalibrationCanvas) startCalibrationCanvas.SetActive(true);
        if (HeadCalibrationManager.Instance != null)
            HeadCalibrationManager.Instance.OnStartCalibrationEnabled();
    }

    // Call this from YOUR distance-calibration confirm. Resumes gaze logging and
    // starts the analysis of the same first image (ellipses follow, as usual).
    public void FinishDistanceCalibration()
    {
        isCalibrating = false;                // gaze logging resumes
        firstImageDone = true;                // analysis text allowed from now on
        isOnCalibrationImage = true;          // instruction texts (analysis/annotation) only on this image

        if (headCalibrationText) headCalibrationText.SetActive(false);
        if (startCalibrationCanvas) startCalibrationCanvas.SetActive(false);   // close distance-collection UI
        if (calibrationManager != null)
        {
            UpdateRxRayCanvasZ(calibrationManager.distanceFromHead);
            newZ = calibrationManager.distanceFromHead;
        }
        ShowNextImage();                      // starts the first analysis image -> ellipses flow
    }

    // Fade out the current image and show the confirmation screen.
    private IEnumerator FadeToConfirmation()
    {
        isTransitioning = true;
        isOnAnalysisConfirmationScreen = false;
        PauseAnalysisTimer();
        SetEllipsesLegend(false);
        gazeHeatmap?.SetVisible(false);
        if (currentImageIndex < shuffledImages.Count && shuffledImages[currentImageIndex].activeSelf)
        {
            CanvasGroup imgCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
            yield return StartCoroutine(Fade(imgCG, 1f, 0f));
            shuffledImages[currentImageIndex].SetActive(false);
        }

        // Fade in next image confirmation
        nextImageConfirmation.SetActive(true);
        CanvasGroup confirmCG = GetOrAddCanvasGroup(nextImageConfirmation);
        confirmCG.alpha = 0f;
        yield return StartCoroutine(Fade(confirmCG, 0f, 1f));

        isOnConfirmationScreen = true;
        isTransitioning = false;
    }

    private IEnumerator FadeToAnalysisConfirmation()
    {
        isTransitioning = true;
        isOnRxRayScreen = false;
        PauseAnalysisTimer();
        speechRecognition?.PauseRecording();
        SetEllipsesLegend(isOnEllipseScreen);
        gazeHeatmap?.SetVisible(false);
        CanvasGroup currentCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
        yield return StartCoroutine(Fade(currentCG, 1f, 0f));
        shuffledImages[currentImageIndex].SetActive(false);

        // Show confirmation canvas
        rxRayImageCanvas.SetActive(true);   // keep the parent canvas active as backdrop
        analysisConcludedConfirmation.SetActive(true);
        CanvasGroup confirmCG = GetOrAddCanvasGroup(analysisConcludedConfirmation);
        confirmCG.alpha = 0f;
        yield return StartCoroutine(Fade(confirmCG, 0f, 1f));

        isOnAnalysisConfirmationScreen = true;

        isTransitioning = false;
    }

    private IEnumerator GoBackToEllipseRoutine()
    {
        eyeTrackingDisc?.SetActive(false);
        gazeHeatmap?.SetVisible(false);

        isTransitioning = true;
        isOnConfirmationScreen = false;

        CanvasGroup confirmCG = GetOrAddCanvasGroup(nextImageConfirmation);
        yield return StartCoroutine(Fade(confirmCG, 1f, 0f));
        nextImageConfirmation.SetActive(false);

        shuffledImages[currentImageIndex].SetActive(true);
        CanvasGroup imgCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
        imgCG.alpha = 0f;
        yield return StartCoroutine(Fade(imgCG, 0f, 1f));
        SetEllipsesLegend(true);
        // Ellipse image is already visible behind — just restore state
        isOnEllipseScreen = true;
        isOnRxRayScreen = true;

        isTransitioning = false;
    }

    private IEnumerator AdvanceImageDirectly()
    {
        isTransitioning = true;
        isOnRxRayScreen = false;
        PauseAnalysisTimer();

        // Fade out current image
        CanvasGroup currentCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
        yield return StartCoroutine(Fade(currentCG, 1f, 0f));
        shuffledImages[currentImageIndex].SetActive(false);

        currentImageIndex++;
        imagesShownSinceLastPause++;
        isOnCalibrationImage = true;             // this is the distance-calibration image (996bc): show instruction texts

        // All images shown -> go to Trial Results
        if (currentImageIndex >= shuffledImages.Count)
        {
            FindFirstObjectByType<EyeCalibration>().EndCalibration();
            Debug.Log("RX-Ray (training): All images shown. Going to Trial Results.");
            int trialIdx = System.Array.IndexOf(panels, trialResultsScreenCanvas);
            StartCoroutine(FadeTransition(rxRayImageCanvas, trialResultsScreenCanvas, false));
            currentIndex = trialIdx;
            isTransitioning = false;
            while (!Mouse.current.rightButton.wasPressedThisFrame)
                yield return null;
            if (SceneManager.GetActiveScene().name != "VRRRRoom Static")
                SceneManager.LoadScene("VRRRRoom Static");
            yield break;
        }

        // Pause every N images (respects pauseBetweenModalities even in training if you want)
        if (imagesShownSinceLastPause >= imagesBetweenPause && pauseBetweenModalities)
        {
            Debug.Log($"RX-Ray (training): {imagesBetweenPause} images shown, pausing.");
            isOnPauseScreen = true;
            rxRayImageCanvas.SetActive(false);
            pauseBeforeChangingAnchorsCanvas.SetActive(true);
            CanvasGroup pauseCG = GetOrAddCanvasGroup(pauseBeforeChangingAnchorsCanvas);
            pauseCG.alpha = 0f;
            yield return StartCoroutine(Fade(pauseCG, 0f, 1f));
            isTransitioning = false;
            yield break;
        }

        // Fade in next image directly
        shuffledImages[currentImageIndex].SetActive(true);
        CanvasGroup nextCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
        nextCG.alpha = 0f;
        yield return StartCoroutine(Fade(nextCG, 0f, 1f));

        Debug.Log($"RX-Ray (training): Showing image {currentImageIndex + 1} of {shuffledImages.Count}");
        isOnRxRayScreen = true;
        CaptureOriginalSprite();            // clean CXR for the overview, before painting
        StartAnalysisTimer();               // fresh 2 minutes for the new image
        speechRecognition?.StartRecording(CurrentImageName());
        isTransitioning = false;
    }

    // Right-click on confirmation: advance to the next image (or end/pause).
    private void ConfirmNextImage()
    {
        StartCoroutine(ConfirmNextImageRoutine());
    }

    private IEnumerator ConfirmNextImageRoutine()
    {
        isTransitioning = true;
        isOnConfirmationScreen = false;

        // Fade out confirmation
        CanvasGroup confirmCG = GetOrAddCanvasGroup(nextImageConfirmation);
        yield return StartCoroutine(Fade(confirmCG, 1f, 0f));
        nextImageConfirmation.SetActive(false);

        currentImageIndex++;
        imagesShownSinceLastPause++;
        isOnCalibrationImage = false;            // past the calibration image -> no more instruction texts

        // All images shown -> go to Trial Results
        if (currentImageIndex >= shuffledImages.Count)
        {
            FindFirstObjectByType<EyeCalibration>().EndCalibration();
            Debug.Log("RX-Ray: All images shown. Going to Trial Results.");
            int trialIdx = System.Array.IndexOf(panels, trialResultsScreenCanvas);
            StartCoroutine(FadeTransition(rxRayImageCanvas, trialResultsScreenCanvas, false));
            currentIndex = trialIdx;
            isTransitioning = false;
            while (!Mouse.current.rightButton.wasPressedThisFrame)
                yield return null;
            if (SceneManager.GetActiveScene().name != "VRRRRoom Static")
                SceneManager.LoadScene("VRRRRoom Static");
            yield break;
        }

        // Pause every N images
        if (imagesShownSinceLastPause >= imagesBetweenPause && pauseBetweenModalities)
        {
            Debug.Log($"RX-Ray: {imagesBetweenPause} images shown, pausing.");
            isOnPauseScreen = true;
            rxRayImageCanvas.SetActive(false);
            pauseBeforeChangingAnchorsCanvas.SetActive(true);
            CanvasGroup pauseCG = GetOrAddCanvasGroup(pauseBeforeChangingAnchorsCanvas);
            pauseCG.alpha = 0f;
            yield return StartCoroutine(Fade(pauseCG, 0f, 1f));
            isTransitioning = false;
            yield break;
        }

        // Show next image
        shuffledImages[currentImageIndex].SetActive(true);
        CanvasGroup nextCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
        nextCG.alpha = 0f;
        yield return StartCoroutine(Fade(nextCG, 0f, 1f));

        Debug.Log($"RX-Ray: Showing image {currentImageIndex + 1} of {shuffledImages.Count}");
        isOnRxRayScreen = true;
        eyeTrackingDisc?.SetActive(true);
        gazeHeatmap?.SetVisible(true);
        SetEllipsesLegend(false);
        CaptureOriginalSprite();            // clean CXR for the overview, before painting
        StartAnalysisTimer();               // fresh 2 minutes for the new image
        speechRecognition?.StartRecording(CurrentImageName());
        isTransitioning = false;
    }

    // -------------------------------------------------------
    // Lesion Overview (between annotation confirmation and next image)
    // -------------------------------------------------------

    private void ShowLesionOverview()
    {
        if (lesionOverview == null) { ConfirmNextImage(); return; }   // safety: no panel -> old behaviour
        StartCoroutine(ShowLesionOverviewRoutine());
    }

    private IEnumerator ShowLesionOverviewRoutine()
    {
        isTransitioning = true;
        isOnConfirmationScreen = false;

        // Fade out the confirmation screen
        if (nextImageConfirmation.activeSelf)
        {
            CanvasGroup confirmCG = GetOrAddCanvasGroup(nextImageConfirmation);
            yield return StartCoroutine(Fade(confirmCG, 1f, 0f));
            nextImageConfirmation.SetActive(false);
        }

        // "Continue" (right on the last lesion) -> advance to the next image's analysis
        lesionOverview.onContinue.RemoveAllListeners();
        lesionOverview.onContinue.AddListener(() =>
        {
            isOnLesionOverviewScreen = false;
            speechRecognition?.StopOverviewRecording();   // save overview audio -> OverviewResults/
            ConfirmNextImage();
        });

        // Overview for the image just annotated (current index, BEFORE the increment).
        // Use the ORIGINAL (unpainted) sprite captured at setup, not the painted one.
        Sprite sprite = null;
        if (currentImageIndex < shuffledImages.Count && shuffledImages[currentImageIndex] != null)
        {
            var go = shuffledImages[currentImageIndex];
            if (!_originalSprites.TryGetValue(go, out sprite))
            {
                var sr = go.GetComponent<SpriteRenderer>();
                if (sr != null) sprite = sr.sprite;
            }
        }
        string userID = trialManager != null ? trialManager.userID : "unknown";

        // Align the overview canvas in front of the head, like the ellipse annotation.
        float dist = calibrationManager != null ? calibrationManager.distanceFromHead : newZ;
        PlaceInFrontOfHead(lesionOverview.transform, dist);

        isOnLesionOverviewScreen = true;
        speechRecognition?.StartOverviewRecording(CurrentImageName());   // record overview audio
        if (overviewInstruction != null)
            lesionOverview.overviewInstructions = new[] { overviewInstruction };   // manage it from here
        lesionOverview.Show(userID, CurrentImageName(), sprite, training && isOnCalibrationImage);

        isTransitioning = false;
    }

    // Left-click on confirmation: go back to the image that was just dismissed.
    private void GoBackToPrevImage()
    {
        StartCoroutine(GoBackToPrevImageRoutine());
    }

    private IEnumerator GoBackToPrevImageRoutine()
    {
        if (isOnEllipseScreen) speechRecognition?.StopRecording();   // continuing into ellipse of this image
        else speechRecognition?.ResumeRecording();                   // back to analysis of the same image
        eyeTrackingDisc?.SetActive(!isOnEllipseScreen);
        gazeHeatmap?.SetVisible(!isOnEllipseScreen);
        SetEllipsesLegend(isOnEllipseScreen);
        isTransitioning = true;
        isOnConfirmationScreen = false;
        isOnAnalysisConfirmationScreen = false;

        // Fade out whichever confirmation is active
        if (nextImageConfirmation.activeSelf)
        {
            CanvasGroup confirmCG = GetOrAddCanvasGroup(nextImageConfirmation);
            yield return StartCoroutine(Fade(confirmCG, 1f, 0f));
            nextImageConfirmation.SetActive(false);
        }

        if (analysisConcludedConfirmation.activeSelf)
        {
            CanvasGroup analysisCG = GetOrAddCanvasGroup(analysisConcludedConfirmation);
            yield return StartCoroutine(Fade(analysisCG, 1f, 0f));
            analysisConcludedConfirmation.SetActive(false);
        }

        // Restore the current image
        shuffledImages[currentImageIndex].SetActive(true);
        CanvasGroup imgCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
        imgCG.alpha = 0f;
        yield return StartCoroutine(Fade(imgCG, 0f, 1f));

        Debug.Log($"RX-Ray: Back to image {currentImageIndex + 1} of {shuffledImages.Count}");
        isOnRxRayScreen = true;

        // Participant chose to keep looking at the SAME image: resume the countdown with the
        // time that was left, never a fresh 2 minutes.
        if (!isOnEllipseScreen)
            StartAnalysisTimer(false);

        isTransitioning = false;
    }

    private IEnumerator ResumeFromPause()
    {
        isTransitioning = true;
        isOnPauseScreen = false;

        CanvasGroup fromCG = GetOrAddCanvasGroup(pauseBeforeChangingAnchorsCanvas);
        yield return StartCoroutine(Fade(fromCG, 1f, 0f));
        pauseBeforeChangingAnchorsCanvas.SetActive(false);

        rxRayImageCanvas.SetActive(true);
        CanvasGroup toCG = GetOrAddCanvasGroup(rxRayImageCanvas);
        toCG.alpha = 0f;
        yield return StartCoroutine(Fade(toCG, 0f, 1f));

        imagesShownSinceLastPause = 0;
        shuffledImages[currentImageIndex].SetActive(true);
        CanvasGroup imgCG = GetOrAddCanvasGroup(shuffledImages[currentImageIndex]);
        imgCG.alpha = 1f;

        Debug.Log($"RX-Ray: Resumed, showing image {currentImageIndex + 1} of {shuffledImages.Count}");
        isOnRxRayScreen = true;
        CaptureOriginalSprite();            // clean CXR for the overview, before painting
        StartAnalysisTimer();               // new image after the pause
        speechRecognition?.StartRecording(CurrentImageName());
        isTransitioning = false;
    }

    // -------------------------------------------------------
    // Fade Transition
    // -------------------------------------------------------

    private IEnumerator FadeTransition(GameObject from, GameObject to, bool enteringRxRay = false)
    {
        isTransitioning = true;
        isOnRxRayScreen = false;
        PauseAnalysisTimer();

        CanvasGroup fromCG = GetOrAddCanvasGroup(from);
        yield return StartCoroutine(Fade(fromCG, 1f, 0f));
        from.SetActive(false);

        to.SetActive(true);

        // prepare the start screen BEFORE the fade-in (without delay)
        if (enteringRxRay)
        {
            SetupRxRayImages();
            if (training)
            {
                isOnEyeCalibrationStartScreen = true;
                eyeCalibration?.SetCalibrationVisible(false);   // hidden circles
                eyeCalibrationStartText.SetActive(true);        // texto linked  BEFORE the fade
                eyeTrackingDisc?.SetActive(false);
                gazeHeatmap?.SetVisible(false);
                if (shuffledImages.Count > 0)
                    shuffledImages[0].SetActive(false);         // imagem hidden back to the text
            }
        }

        CanvasGroup toCG = GetOrAddCanvasGroup(to);
        toCG.alpha = 0f;
        yield return StartCoroutine(Fade(toCG, 0f, 1f));        // text does fade TOGETHER with the canvas

        if (enteringRxRay)
        {
            isOnRxRayScreen = true;
            SetEllipsesLegend(false);

            if (!training)       // in the normal flow, gaze/heatmap run
            {
                eyeTrackingDisc?.SetActive(true);
                gazeHeatmap?.SetVisible(true);
            }

            if (calibrationManager != null)
            {
                float distance = PlayerPrefs.GetFloat("CalibratedDistance", 1.5f);
                calibrationManager.SetDistanceFromHead(distance);
                calibrationManager.Recenter();
            }

            if (!training)       // timer just run in the normal flow
            {
                CaptureOriginalSprite();     // clean CXR for the overview, before painting
                StartAnalysisTimer();
                speechRecognition?.StartRecording(CurrentImageName());
            }
        }

        isTransitioning = false;
    }

    private IEnumerator Fade(CanvasGroup cg, float from, float to)
    {
        float elapsed = 0f;
        cg.alpha = from;
        while (elapsed < fadeDuration)
        {
            elapsed += Time.deltaTime;
            cg.alpha = Mathf.Lerp(from, to, elapsed / fadeDuration);
            yield return null;
        }
        cg.alpha = to;
    }

    private CanvasGroup GetOrAddCanvasGroup(GameObject go)
    {
        CanvasGroup cg = go.GetComponent<CanvasGroup>();
        if (cg == null) cg = go.AddComponent<CanvasGroup>();
        return cg;
    }

    // -------------------------------------------------------
    // Helpers
    // -------------------------------------------------------

    private void HideAll()
    {
        foreach (var panel in panels)
            if (panel != null) panel.SetActive(false);
    }

    private void SetEllipsesLegend(bool active)
    {
        ellipsesLegend.SetActive(active);
        if (vrCursorRect != null)
            vrCursorRect.gameObject.SetActive(active);

#if !UNITY_ANDROID
                    UnityEngine.Cursor.lockState = active ? CursorLockMode.None : CursorLockMode.Locked;
                    UnityEngine.Cursor.visible = false;
#endif

        // Recenter the RX-Ray canvas in front of the headset when entering ellipse screen
        if (active && calibrationManager != null)
            calibrationManager.Recenter();
    }
}