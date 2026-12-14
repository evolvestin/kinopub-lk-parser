document.addEventListener('click', async (event) => {
    const button = event.target.closest('.runtime-reveal-button');
    if (!button) return;

    const control = button.closest('.runtime-secret-control');
    const value = control.querySelector('.runtime-secret-value');
    if (button.dataset.revealed === 'true') {
        value.textContent = '••••••••';
        button.dataset.revealed = 'false';
        button.querySelector('span:last-child').textContent = 'Reveal';
        button.setAttribute('aria-label', 'Reveal secret value');
        return;
    }

    button.disabled = true;
    button.querySelector('span:last-child').textContent = 'Loading';
    try {
        const response = await fetch(button.dataset.revealUrl, {
            credentials: 'same-origin',
            headers: { Accept: 'application/json' },
            cache: 'no-store',
        });
        if (!response.ok) throw new Error(`Request failed (${response.status})`);

        const data = await response.json();
        value.textContent = data.value || 'Empty';
        button.dataset.revealed = 'true';
        button.querySelector('span:last-child').textContent = 'Hide';
        button.setAttribute('aria-label', 'Hide secret value');
    } catch (error) {
        button.querySelector('span:last-child').textContent = 'Retry';
        button.title = 'Could not reveal this value. Try again.';
    } finally {
        button.disabled = false;
    }
});
