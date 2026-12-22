document.addEventListener('DOMContentLoaded', function () {
    const logContainer = document.querySelector('.card-body.bg-black.custom-scroll');
    if (logContainer) {
        logContainer.scrollTop = logContainer.scrollHeight;
    }

    document.querySelectorAll('.process-link').forEach(link => {
        link.addEventListener('click', function (e) {
            e.preventDefault();
            window.location.href = this.href;
        });
    });

    const forceStopBtn = document.getElementById('forceStopOverlayBtn');
    if (forceStopBtn) {
        forceStopBtn.addEventListener('click', function () {
            window.location.href = window.location.pathname + '?status=stopped';
        });
    }

    document.querySelectorAll('[data-run-process]').forEach(button => {
        button.addEventListener('click', function () {
            runProcess(button.dataset.runProcess);
        });
    });

    document.querySelectorAll('img[data-fallback-src]').forEach(img => {
        img.addEventListener('error', function () {
            const fallback = img.dataset.fallbackSrc;
            if (!fallback) {
                return;
            }
            delete img.dataset.fallbackSrc;
            img.src = fallback;
        });
    });

    document.querySelectorAll('img.smoothing-plot-img').forEach(img => {
        const hideSpinner = () => {
            const spinnerId = img.dataset.spinnerId;
            if (spinnerId) {
                const spinner = document.getElementById(spinnerId);
                if (spinner) {
                    spinner.style.display = 'none';
                }
            }
        };
        const showLoaded = () => {
            img.style.opacity = '1';
            hideSpinner();
        };
        const showError = () => {
            hideSpinner();
            if (img.parentElement) {
                img.parentElement.innerHTML = '<div class="text-center text-muted py-5">No keypoint data available. Run keypoint extraction first.</div>';
            }
        };

        img.addEventListener('load', showLoaded);
        img.addEventListener('error', showError);

        if (img.complete) {
            if (img.naturalWidth > 0) {
                showLoaded();
            } else {
                showError();
            }
        }
    });
});

function getWorkflowUrl() {
    const pathParts = window.location.pathname.split('/');
    const projectName = pathParts[2];
    return `/project/${projectName}/workflow`;
}

function runProcess(processType) {
    const workflowUrl = new URL(window.location.origin + getWorkflowUrl());
    if (processType) {
        workflowUrl.searchParams.set('from_legacy_step', processType);
    }
    window.location.href = workflowUrl.toString();
}
