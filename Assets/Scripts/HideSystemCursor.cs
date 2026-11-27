using UnityEngine;

public class HideSystemCursor : MonoBehaviour
{
    void OnEnable() { Hide(); }
    void Update() { if (Cursor.visible) Hide(); }   // volta a esconder se reaparecer

    void Hide()
    {
        Cursor.visible = false;                        // esconde o ponteiro do Windows
        Cursor.lockState = CursorLockMode.Confined;    // mantém-no dentro da janela do Game;
                                                       // a posição continua a funcionar
    }
}
