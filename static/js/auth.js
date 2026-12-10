/*
 * Blissful session login.
 *
 * The API token is only ever sent to /api/login over a same-origin request.
 * On success the server sets an HttpOnly, SameSite=Lax session cookie, and all
 * subsequent UI calls use the browser's normal same-origin cookie. The token
 * is never rendered into the page or kept in JavaScript storage.
 */
(function () {
    'use strict';

    var gate = null;
    var tokenInput = null;
    var errorBox = null;

    function ensureGate() {
        if (document.getElementById('blissful-auth-gate')) {
            gate = document.getElementById('blissful-auth-gate');
            tokenInput = document.getElementById('blissful-auth-token');
            errorBox = document.getElementById('blissful-auth-error');
            return !!gate;
        }

        gate = document.createElement('div');
        gate.id = 'blissful-auth-gate';
        gate.setAttribute('role', 'dialog');
        gate.setAttribute('aria-modal', 'true');
        gate.style.cssText = [
            'position:fixed', 'inset:0', 'z-index:2147483000',
            'display:none', 'align-items:center', 'justify-content:center',
            'background:rgba(15,23,42,0.82)', 'padding:20px'
        ].join(';');

        var card = document.createElement('div');
        card.style.cssText = [
            'background:#fff', 'color:#111827', 'border-radius:14px',
            'padding:28px', 'max-width:420px', 'width:100%',
            'box-shadow:0 24px 60px rgba(0,0,0,0.35)'
        ].join(';');

        var title = document.createElement('h2');
        title.textContent = 'Sign in to Blissful';
        title.style.cssText = 'margin:0 0 8px;font-size:22px;';

        var copy = document.createElement('p');
        copy.textContent = 'Enter the API token configured for this Blissful instance.';
        copy.style.cssText = 'margin:0 0 18px;color:#4b5563;line-height:1.45;';

        tokenInput = document.createElement('input');
        tokenInput.type = 'password';
        tokenInput.id = 'blissful-auth-token';
        tokenInput.autocomplete = 'current-password';
        tokenInput.placeholder = 'API token';
        tokenInput.style.cssText = [
            'width:100%', 'box-sizing:border-box', 'padding:12px',
            'border:2px solid #d1d5db', 'border-radius:8px', 'font-size:15px'
        ].join(';');

        errorBox = document.createElement('div');
        errorBox.id = 'blissful-auth-error';
        errorBox.className = 'hidden';
        errorBox.style.cssText = 'margin-top:10px;color:#b91c1c;font-size:14px;';

        var button = document.createElement('button');
        button.type = 'button';
        button.id = 'blissful-auth-submit';
        button.textContent = 'Sign in';
        button.style.cssText = [
            'width:100%', 'margin-top:14px', 'padding:12px',
            'border:0', 'border-radius:8px', 'background:#4f46e5',
            'color:#fff', 'font-weight:700', 'font-size:15px', 'cursor:pointer'
        ].join(';');

        button.addEventListener('click', submitLogin);
        tokenInput.addEventListener('keydown', function (event) {
            if (event.key === 'Enter') {
                event.preventDefault();
                submitLogin();
            }
        });

        card.appendChild(title);
        card.appendChild(copy);
        card.appendChild(tokenInput);
        card.appendChild(errorBox);
        card.appendChild(button);
        gate.appendChild(card);
        document.body.appendChild(gate);
        return true;
    }

    function showGate() {
        if (!ensureGate()) return;
        gate.style.display = 'flex';
        tokenInput.value = '';
        errorBox.classList.add('hidden');
        errorBox.textContent = '';
        tokenInput.focus();
    }

    function hideGate() {
        if (gate) gate.style.display = 'none';
    }

    function setError(message) {
        if (!errorBox) return;
        errorBox.textContent = message;
        errorBox.classList.remove('hidden');
    }

    function submitLogin() {
        if (!tokenInput) return;
        var token = tokenInput.value.trim();
        if (!token) {
            setError('Enter the API token.');
            return;
        }
        fetch('/api/login', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            credentials: 'same-origin',
            body: JSON.stringify({ token: token })
        }).then(function (response) {
            if (response.ok) {
                location.reload();
                return;
            }
            setError('That token is not valid for this instance.');
        }).catch(function () {
            setError('Could not reach the server. Check your connection and try again.');
        });
    }

    function checkAuth() {
        fetch('/api/auth/status', { credentials: 'same-origin' })
            .then(function (response) { return response.json(); })
            .then(function (data) {
                if (data && data.required && !data.authenticated) {
                    showGate();
                } else {
                    hideGate();
                }
            })
            .catch(function () {
                // If status itself is unreachable, leave the page; API calls
                // will reveal a 401 by showing the gate.
            });
    }

    // A 401 from any API call (for example an expired session) brings the
    // gate back without requiring a page reload.
    var nativeFetch = window.fetch;
    window.fetch = function (input, init) {
        var url = typeof input === 'string' ? input : (input && input.url) || '';
        if (url.indexOf('/api/login') === 0 || url.indexOf('/api/auth/status') === 0) {
            return nativeFetch.apply(this, arguments);
        }
        var promise = nativeFetch.apply(this, arguments);
        return promise.then(function (response) {
            if (response.status === 401) showGate();
            return response;
        });
    };

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', checkAuth);
    } else {
        checkAuth();
    }
})();
