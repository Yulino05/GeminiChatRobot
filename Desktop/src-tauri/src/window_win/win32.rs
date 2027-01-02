use super::geometry::{RectI32, WorkArea};

/// Pure transactional helper that updates extended window style and rolls back to `current`
/// if `notify_frame_changed` (`SetWindowPos`) fails, keeping OS and WebView state consistent.
pub fn apply_exstyle_with_rollback<FSet, FPos>(
    current: isize,
    next: isize,
    mut set_style: FSet,
    mut notify_frame_changed: FPos,
) -> Result<(), String>
where
    FSet: FnMut(isize) -> Result<(), String>,
    FPos: FnMut() -> Result<(), String>,
{
    if next == current {
        return Ok(());
    }
    set_style(next)?;
    if let Err(err) = notify_frame_changed() {
        let _ = set_style(current);
        let _ = notify_frame_changed();
        return Err(err);
    }
    Ok(())
}

/// Applies Win32 `WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW` plus `WS_EX_LAYERED | WS_EX_TRANSPARENT`
/// when `click_through` is enabled, strictly verifying all Win32 error codes and rolling back
/// `GWL_EXSTYLE` if `SetWindowPos` fails.
#[cfg(windows)]
pub fn apply_pet_win32_styles(hwnd_raw: isize, click_through: bool) -> Result<(), String> {
    use windows_sys::Win32::Foundation::{GetLastError, SetLastError, HWND};
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        GetWindowLongPtrW, SetWindowLongPtrW, SetWindowPos, GWL_EXSTYLE, SWP_FRAMECHANGED,
        SWP_NOACTIVATE, SWP_NOMOVE, SWP_NOSIZE, SWP_NOZORDER, WS_EX_LAYERED, WS_EX_NOACTIVATE,
        WS_EX_TOOLWINDOW, WS_EX_TRANSPARENT,
    };

    if hwnd_raw == 0 {
        return Err("invalid null HWND".to_string());
    }
    let hwnd = hwnd_raw as HWND;
    let current = unsafe {
        SetLastError(0);
        let value = GetWindowLongPtrW(hwnd, GWL_EXSTYLE);
        if value == 0 && GetLastError() != 0 {
            return Err("Win32 GetWindowLongPtrW failed".to_string());
        }
        value
    };

    let mut next = current | (WS_EX_NOACTIVATE as isize) | (WS_EX_TOOLWINDOW as isize);
    if click_through {
        next |= (WS_EX_LAYERED as isize) | (WS_EX_TRANSPARENT as isize);
    } else {
        next &= !(WS_EX_TRANSPARENT as isize);
    }

    apply_exstyle_with_rollback(
        current,
        next,
        |style| unsafe {
            SetLastError(0);
            let prev = SetWindowLongPtrW(hwnd, GWL_EXSTYLE, style);
            if prev == 0 && GetLastError() != 0 {
                Err("Win32 SetWindowLongPtrW failed".to_string())
            } else {
                Ok(())
            }
        },
        || unsafe {
            let pos_ok = SetWindowPos(
                hwnd,
                std::ptr::null_mut(),
                0,
                0,
                0,
                0,
                SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED,
            );
            if pos_ok == 0 {
                Err("Win32 SetWindowPos failed".to_string())
            } else {
                Ok(())
            }
        },
    )
}

#[cfg(not(windows))]
pub fn apply_pet_win32_styles(_hwnd_raw: isize, _click_through: bool) -> Result<(), String> {
    Ok(())
}

/// Enumerates all connected display monitors' `WorkArea` rectangles (excluding OS taskbars).
#[cfg(windows)]
pub fn enumerate_monitor_work_areas() -> Vec<WorkArea> {
    use windows_sys::Win32::Foundation::{BOOL, LPARAM, RECT};
    use windows_sys::Win32::Graphics::Gdi::{
        EnumDisplayMonitors, GetMonitorInfoW, HDC, HMONITOR, MONITORINFO,
    };

    unsafe extern "system" fn enum_proc(
        hmonitor: HMONITOR,
        _hdc: HDC,
        _lprc: *mut RECT,
        dw_data: LPARAM,
    ) -> BOOL {
        if dw_data == 0 {
            return 1;
        }
        let areas = &mut *(dw_data as *mut Vec<WorkArea>);
        let mut info: MONITORINFO = std::mem::zeroed();
        info.cbSize = std::mem::size_of::<MONITORINFO>() as u32;
        if GetMonitorInfoW(hmonitor, &mut info) != 0 {
            let rc = info.rcWork;
            let area = RectI32::new(rc.left, rc.top, rc.right, rc.bottom);
            if area.is_valid() {
                areas.push(area);
            }
        }
        1
    }

    let mut areas: Vec<WorkArea> = Vec::new();
    unsafe {
        EnumDisplayMonitors(
            std::ptr::null_mut(),
            std::ptr::null(),
            Some(enum_proc),
            (&mut areas as *mut Vec<WorkArea>) as LPARAM,
        );
    }
    areas
}

#[cfg(not(windows))]
pub fn enumerate_monitor_work_areas() -> Vec<WorkArea> {
    vec![RectI32::new(0, 0, 1920, 1040)]
}

#[cfg(windows)]
pub fn get_cursor_pos() -> Option<(i32, i32)> {
    use windows_sys::Win32::Foundation::POINT;
    use windows_sys::Win32::UI::WindowsAndMessaging::GetCursorPos;

    let mut pt = POINT { x: 0, y: 0 };
    unsafe {
        if GetCursorPos(&mut pt) != 0 {
            Some((pt.x, pt.y))
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn get_cursor_pos() -> Option<(i32, i32)> {
    None
}

#[cfg(windows)]
pub fn get_window_rect(hwnd_raw: isize) -> Option<RectI32> {
    use windows_sys::Win32::Foundation::{HWND, RECT};
    use windows_sys::Win32::UI::WindowsAndMessaging::GetWindowRect;

    if hwnd_raw == 0 {
        return None;
    }
    let mut rc = RECT {
        left: 0,
        top: 0,
        right: 0,
        bottom: 0,
    };
    unsafe {
        if GetWindowRect(hwnd_raw as HWND, &mut rc) != 0 {
            Some(RectI32::new(rc.left, rc.top, rc.right, rc.bottom))
        } else {
            None
        }
    }
}

#[cfg(not(windows))]
pub fn get_window_rect(_hwnd_raw: isize) -> Option<RectI32> {
    None
}

/// Checks whether the primary left mouse button is currently held down via Win32 `GetAsyncKeyState`.
#[cfg(windows)]
pub fn is_left_mouse_button_down() -> bool {
    use windows_sys::Win32::UI::Input::KeyboardAndMouse::{GetAsyncKeyState, VK_LBUTTON};
    unsafe { ((GetAsyncKeyState(i32::from(VK_LBUTTON)) as u16) & 0x8000) != 0 }
}

#[cfg(not(windows))]
pub fn is_left_mouse_button_down() -> bool {
    false
}

/// Moves a Win32 window directly to physical `(x, y)` without activating or changing Z-order/size.
#[cfg(windows)]
pub fn move_window_no_activate(hwnd_raw: isize, x: i32, y: i32) -> bool {
    use windows_sys::Win32::Foundation::HWND;
    use windows_sys::Win32::UI::WindowsAndMessaging::{
        SetWindowPos, SWP_NOACTIVATE, SWP_NOSIZE, SWP_NOZORDER,
    };

    if hwnd_raw == 0 {
        return false;
    }
    unsafe {
        SetWindowPos(
            hwnd_raw as HWND,
            std::ptr::null_mut(),
            x,
            y,
            0,
            0,
            SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE,
        ) != 0
    }
}

#[cfg(not(windows))]
pub fn move_window_no_activate(_hwnd_raw: isize, _x: i32, _y: i32) -> bool {
    false
}

/// Removes Win11 DWM 1px ghost border and rounded corner clipping on borderless transparent
/// Tauri WebView2 windows.
#[cfg(windows)]
pub fn apply_win11_transparent_dwm(hwnd_raw: isize) {
    use windows_sys::Win32::Foundation::HWND;
    use windows_sys::Win32::Graphics::Dwm::{
        DwmSetWindowAttribute, DWMWA_BORDER_COLOR, DWMWA_WINDOW_CORNER_PREFERENCE,
        DWMWCP_DONOTROUND,
    };

    if hwnd_raw == 0 {
        return;
    }
    let hwnd = hwnd_raw as HWND;
    unsafe {
        let no_round: i32 = DWMWCP_DONOTROUND;
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_WINDOW_CORNER_PREFERENCE as u32,
            (&no_round as *const i32).cast(),
            std::mem::size_of::<i32>() as u32,
        );
        let no_border: u32 = 0xFFFF_FFFE;
        let _ = DwmSetWindowAttribute(
            hwnd,
            DWMWA_BORDER_COLOR as u32,
            (&no_border as *const u32).cast(),
            std::mem::size_of::<u32>() as u32,
        );
    }
}

#[cfg(not(windows))]
pub fn apply_win11_transparent_dwm(_hwnd_raw: isize) {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn apply_exstyle_with_rollback_restores_current_when_frame_notify_fails() {
        use std::cell::RefCell;

        let style = RefCell::new(0x0008_0080isize);
        let log = RefCell::new(Vec::<String>::new());

        let result = apply_exstyle_with_rollback(
            0x0008_0080,
            0x0008_00A0,
            |next_style| {
                log.borrow_mut().push(format!("set:{next_style:#x}"));
                *style.borrow_mut() = next_style;
                Ok(())
            },
            || {
                let first_call = !log.borrow().iter().any(|s| s == "pos:fail");
                if first_call {
                    log.borrow_mut().push("pos:fail".to_string());
                    Err("Win32 SetWindowPos failed".to_string())
                } else {
                    log.borrow_mut().push("pos:rollback".to_string());
                    Ok(())
                }
            },
        );

        assert!(result.is_err());
        assert_eq!(*style.borrow(), 0x0008_0080, "style must be rolled back");
        assert_eq!(
            *log.borrow(),
            vec!["set:0x800a0", "pos:fail", "set:0x80080", "pos:rollback"]
        );
    }
}
