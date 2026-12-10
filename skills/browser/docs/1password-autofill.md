# 1Password autofill

Use this when logging in with the configured 1Password extension. For initial configuration, read [1Password setup](1password-setup.md). Keep passwords, cookies, and other secrets out of printed output.

1Password shows two panels inside the page. A snapshot reports each one as a status line but lists none of its entries, and refs can't reach them; screenshots show both, so select entries with `click_at`.

- **Sign-in prompt** (1Password's universal sign-in): a bar at the top of a login page that appears when the page loads, with the status `1Password Sign in options are available`. Each entry is a saved login or passkey for the site with a Sign in button, which fills and submits the login. 1Password tries to carry the later steps as well, yet a later step can still bring its own prompt, such as Use passkey, that needs another click.
- **Inline menu**: the list under a focused sign-in field, with the status `1Password menu is available`. It may stay collapsed, notably while the sign-in prompt shows; `ArrowDown` opens it.

## Sign in

After the page loads, look in the snapshot for the sign-in prompt's status. Without it, click the sign-in field, or its label if the label covers it, and look for the inline menu's status. With neither, 1Password isn't available on this page, so skip the screenshot and follow [Login and human unblock](../SKILL.md#login-and-human-unblock). Otherwise take a screenshot and `click_at` the entry for the task's account, preferring the sign-in prompt's Sign in button when both panels show, since it also submits. Selecting an entry starts a fill, a submit or a passkey check that finishes later, so wait or poll until the page settles, then check the snapshot; a filled password field shows `••••••••`. Signed in: done. Otherwise clear the login steps the snapshot shows, such as a password field or a Next button. Take another screenshot only when none remain: the next step then likely waits in a 1Password prompt, such as Use passkey, which only a screenshot shows.

```python
thread.emit(thread.snapshot())  # look for the 1Password status lines
thread.screenshot("/tmp/surf-login.png")
# view the screenshot, then click Sign in on the prompt's entry for the task's account
thread.click_at(1397, 47)
thread.sleep(3000)
thread.emit(thread.snapshot())  # signed in? else clear visible steps, then screenshot
```

- If several entries could match and the task doesn't say which, ask the user.
- Coordinates are in the screenshot file's pixels; if your view of the image is downscaled, scale the point back up.
- Without image viewing, `ArrowDown` then `Enter` in the inline menu fills its first entry; use this only when any saved login suits the task.
- If no panel appears, 1Password is locked, or the account has no entry, follow [Login and human unblock](../SKILL.md#login-and-human-unblock).
