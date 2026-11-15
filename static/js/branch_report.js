document.addEventListener('DOMContentLoaded', function () {
    const shareButton = document.getElementById('shareBranchReportExcel');
    const status = document.getElementById('branchReportShareStatus');
    const fallback = document.getElementById('branchReportShareFallback');

    if (!shareButton || !status || !fallback) {
        return;
    }

    const downloadMessage = 'Прямая отправка файла недоступна. Скачайте Excel кнопкой выше и прикрепите его в WhatsApp вручную.';
    const sessionMessage = 'Сеанс истёк или у вас нет доступа. Войдите в систему и снова откройте отчёт.';
    const networkMessage = 'Не удалось подготовить Excel: проверьте подключение и повторите попытку.';
    const exportMessage = 'Сервер вернул неожиданный ответ вместо Excel-файла. Обновите отчёт или скачайте Excel отдельно.';
    const shareErrorMessage = 'Не удалось открыть меню отправки. Попробуйте скачать Excel и прикрепить его вручную.';
    const excelContentType = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet';

    let reportFile = null;
    let preparationRequest = null;
    let selectionVersion = 0;
    let sharing = false;

    function supportsFileSharing(file) {
        if (typeof navigator.share !== 'function') {
            return false;
        }
        if (typeof navigator.canShare !== 'function') {
            return true;
        }
        try {
            return navigator.canShare({ files: [file] });
        } catch (error) {
            return false;
        }
    }

    function showFallback(message, showWhatsAppLink) {
        fallback.hidden = !showWhatsAppLink;
        status.textContent = message;
        shareButton.disabled = true;
        shareButton.removeAttribute('aria-busy');
    }

    function discardPreparedFile() {
        selectionVersion += 1;
        reportFile = null;
        shareButton.disabled = true;
        shareButton.removeAttribute('aria-busy');
        if (preparationRequest) {
            preparationRequest.abort();
            preparationRequest = null;
        }
    }

    const filters = [
        document.getElementById('branchReportBranch'),
        document.getElementById('branchReportMonth'),
        document.getElementById('branchReportStartDate'),
        document.getElementById('branchReportEndDate')
    ];
    filters.forEach(function (filter) {
        if (filter) {
            filter.addEventListener('change', function () {
                discardPreparedFile();
                fallback.hidden = true;
                status.textContent = 'Фильтры изменены. Примените их, чтобы открыть новый отчёт перед отправкой.';
            });
        }
    });

    if (typeof navigator.share !== 'function') {
        showFallback(downloadMessage, true);
        return;
    }

    fallback.hidden = true;
    const currentSelectionVersion = selectionVersion;
    preparationRequest = new AbortController();
    shareButton.setAttribute('aria-busy', 'true');
    status.textContent = shareButton.dataset.preparingMessage || 'Подготавливается файл Excel для отправки…';

    fetch(shareButton.dataset.exportUrl, {
        credentials: 'same-origin',
        signal: preparationRequest.signal
    })
        .then(function (response) {
            if (
                response.status === 401
                || response.status === 403
                || (
                    response.redirected
                    && new URL(response.url).pathname.endsWith('/login')
                )
            ) {
                throw new Error('session-expired');
            }
            if (!response.ok) {
                throw new Error('export-failed');
            }

            const contentType = (response.headers.get('Content-Type') || '')
                .split(';', 1)[0]
                .trim()
                .toLowerCase();
            if (contentType !== excelContentType) {
                throw new Error('unexpected-content-type');
            }
            return response.blob();
        })
        .then(function (blob) {
            if (currentSelectionVersion !== selectionVersion) {
                return;
            }
            reportFile = new File([blob], shareButton.dataset.filename, {
                type: excelContentType
            });
            preparationRequest = null;
            shareButton.removeAttribute('aria-busy');

            if (supportsFileSharing(reportFile)) {
                fallback.hidden = true;
                status.textContent = '';
                shareButton.disabled = false;
            } else {
                showFallback(downloadMessage, true);
            }
        })
        .catch(function (error) {
            if (error.name === 'AbortError' || currentSelectionVersion !== selectionVersion) {
                return;
            }
            preparationRequest = null;
            if (error.message === 'session-expired') {
                showFallback(sessionMessage);
            } else if (error.message === 'unexpected-content-type') {
                showFallback(exportMessage);
            } else if (error instanceof TypeError) {
                showFallback(networkMessage);
            } else {
                showFallback(exportMessage);
            }
        });

    shareButton.addEventListener('click', function () {
        if (sharing || !reportFile || shareButton.disabled) {
            return;
        }
        if (!supportsFileSharing(reportFile)) {
            showFallback(downloadMessage, true);
            return;
        }

        sharing = true;
        const shareSelectionVersion = selectionVersion;
        shareButton.disabled = true;
        shareButton.setAttribute('aria-busy', 'true');
        status.textContent = '';

        let shareOperation;
        try {
            shareOperation = navigator.share({ files: [reportFile] });
        } catch (error) {
            sharing = false;
            shareButton.disabled = false;
            shareButton.removeAttribute('aria-busy');
            showFallback(shareErrorMessage);
            return;
        }

        Promise.resolve(shareOperation)
            .then(function () {
                if (shareSelectionVersion === selectionVersion) {
                    status.textContent = 'Системное меню отправки закрыто. Этот сайт не может подтвердить доставку файла.';
                }
            })
            .catch(function (error) {
                if (shareSelectionVersion !== selectionVersion) {
                    return;
                }
                if (error.name === 'AbortError') {
                    status.textContent = '';
                    return;
                }
                showFallback(shareErrorMessage);
            })
            .finally(function () {
                sharing = false;
                shareButton.removeAttribute('aria-busy');
                if (shareSelectionVersion !== selectionVersion) {
                    shareButton.disabled = true;
                } else if (reportFile && !fallback.hidden) {
                    shareButton.disabled = true;
                } else {
                    shareButton.disabled = false;
                }
            });
    });
});
