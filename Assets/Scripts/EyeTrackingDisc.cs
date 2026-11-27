using UnityEngine;

public class EyeTrackingDisc : MonoBehaviour
{
    [Header("References")]
    public OVREyeGaze leftEye;   // drag OVREyeGaze GameObject
    public OVREyeGaze rightEye;  // drag OVREyeGaze GameObject
    public Transform rxRayImageRoot;

    [Tooltip("When true, the disc follows the gaze even when the ray hits no collider (e.g. the UI " +
             "calibration circles): it is projected to 'calibrationDistance' along the gaze. " +
             "Set by UIManager during eye calibration.")]
    public bool followAnySurface = false;
    [Tooltip("Distance (m) to project the disc along the gaze when nothing is hit (calibration plane, ~2 m).")]
    public float calibrationDistance = 2f;

    private Renderer _renderer;

    private bool isActive = false;

    public void SetActive(bool active)
    {
        isActive = active;
        if (!active) SetVisible(false);
    }

    private void Awake()
    {
        _renderer = GetComponent<Renderer>();
        SetVisible(false);
    }

    private void Update()
    {
        if (!isActive) return;

        // Average both eyes for more stable gaze
        OVREyeGaze activeEye = (leftEye != null && leftEye.EyeTrackingEnabled)
                               ? leftEye : rightEye;

        if (activeEye == null || !activeEye.EyeTrackingEnabled)
        {
            SetVisible(false);
            return;
        }

        Ray gazeRay = new Ray(activeEye.transform.position,
                              activeEye.transform.forward);

        if (Physics.Raycast(gazeRay, out RaycastHit hit, 50f))
        {
            // During analysis the disc is restricted to the CXR image; during eye
            // calibration (followAnySurface) it follows the gaze onto any surface too.
            if (!followAnySurface && rxRayImageRoot != null &&
                !hit.transform.IsChildOf(rxRayImageRoot) &&
                hit.transform != rxRayImageRoot)
            {
                SetVisible(false);
                return;
            }

            //Vector3 target = hit.point + hit.normal * surfaceOffset;
            //transform.position = Vector3.Lerp(transform.position, target,Time.deltaTime * followSpeed);
            transform.position = hit.point;
            transform.rotation = Quaternion.LookRotation(hit.normal);
            SetVisible(true);
        }
        else if (followAnySurface)
        {
            // Eye calibration: the circles are UI (no collider), so nothing is hit.
            // Project the disc to a fixed distance along the gaze so it still follows the eye.
            transform.position = gazeRay.origin + gazeRay.direction * calibrationDistance;
            transform.rotation = Quaternion.LookRotation(gazeRay.direction);
            SetVisible(true);
        }
        else
        {
            SetVisible(false);
        }
    }

    private void SetVisible(bool v)
    {
        if (_renderer != null && _renderer.enabled != v)
            _renderer.enabled = v;
    }
}