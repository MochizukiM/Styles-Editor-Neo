/*
 * Copyright 2026 MochizukiM
 *
 * 本文件是 chrisgoringe/Styles-Editor 的衍生作品（derivative work）：
 *   https://github.com/chrisgoringe/Styles-Editor
 * 原作品以 Apache License 2.0 授权。本文件已重写，改动说明见 NOTICE。
 *
 * Licensed under the Apache License, Version 2.0 (the "License");
 * you may not use this file except in compliance with the License.
 * You may obtain a copy of the License at
 *
 *     http://www.apache.org/licenses/LICENSE-2.0
 *
 * Unless required by applicable law or agreed to in writing, software
 * distributed under the License is distributed on an "AS IS" BASIS,
 * WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
 * See the License for the specific language governing permissions and
 * limitations under the License.
 */

/*
 * 样式编辑器 Neo —— 前端辅助脚本
 *
 * Gradio 4 的数据表格是虚拟滚动的（只有可见行存在于 DOM 里），筛选又放在
 * 服务端做，所以这个文件只负责两件事：行选中，以及键盘快捷键。
 *
 * 所有修改都先 POST 到扩展自己的 FastAPI 接口，再点一下隐藏的“应用”按钮
 * 让界面刷新，因此除了读取需要的单元格文本之外，完全不依赖 Gradio 表格
 * 的内部结构。
 *
 * 单选编辑模式：表格里只有当前选中的那个样式文件，所以行标识只需要“名称”。
 */
(() => {
    "use strict";

    const API = "styles-editor-neo";
    const GRID_ID = "style_editor_grid";
    const HANDLE_ID = "style_editor_handle_api";
    // 列顺序：排序, 名称, 正向提示词, 负向提示词, 备注
    const NAME_COL = 1;

    const SELECTED_BG = "rgba(255, 136, 68, 0.35)";

    let selected = [];

    /* ------------------------------------------------------------------ */
    /* 基础工具                                                            */
    /* ------------------------------------------------------------------ */
    function apiBase() {
        const path = window.location.pathname || "/";
        const dir = path.endsWith("/") ? path : path.replace(/[^/]*$/, "");
        return dir + API;
    }

    function post(op, payload) {
        return fetch(apiBase() + "/op", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(Object.assign({ op: op }, payload || {})),
        }).catch((err) => console.error("[样式编辑器]", err));
    }

    function grid() {
        return document.getElementById(GRID_ID);
    }

    function cells(tr) {
        return tr ? tr.querySelectorAll("td") : [];
    }

    function cellText(td) {
        if (!td) return "";
        const editor = td.querySelector("input, textarea");
        const raw = editor ? editor.value : td.innerText || td.textContent || "";
        return raw.replace(/\s+/g, " ").trim();
    }

    function rowRef(tr) {
        return { name: cellText(cells(tr)[NAME_COL]) };
    }

    function clickHandle() {
        const btn = document.getElementById(HANDLE_ID);
        if (btn) {
            btn.click();
        } else {
            console.warn("[样式编辑器] 找不到桥接按钮");
        }
    }

    function clearSelection() {
        selected.forEach((tr) => {
            tr.style.backgroundColor = "";
        });
        selected = [];
    }

    function selectRow(tr) {
        if (!tr || selected.includes(tr)) return;
        selected.push(tr);
        tr.style.backgroundColor = SELECTED_BG;
    }

    function isEditing(target) {
        if (!target) return false;
        const tag = target.tagName;
        return tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT";
    }

    /* ------------------------------------------------------------------ */
    /* 操作                                                                */
    /* ------------------------------------------------------------------ */
    function run(op, value) {
        const rows = selected.map(rowRef).filter((r) => r.name);
        if (!rows.length) return;
        clearSelection();
        post(op, { rows: rows, value: value || "" }).then(clickHandle);
    }

    function seDelete() {
        if (!selected.length) return;
        const names = selected.map(rowRef).filter((r) => r.name).map((r) => r.name);
        if (!names.length) return;
        const preview = names.slice(0, 5).join("、") + (names.length > 5 ? " 等" : "");
        if (!confirm("确定删除 " + names.length + " 个样式吗？\n\n" + preview)) return;
        run("delete");
    }

    function seDuplicate() {
        run("duplicate");
    }

    function seRefreshStyles() {
        ["refresh_txt2img_styles", "refresh_img2img_styles"].forEach((id) => {
            const btn = document.getElementById(id);
            if (btn) btn.click();
        });
    }

    /* ------------------------------------------------------------------ */
    /* 事件绑定                                                            */
    /* ------------------------------------------------------------------ */
    function seInit() {
        if (!document.getElementById("se-style-rules")) {
            const style = document.createElement("style");
            style.id = "se-style-rules";
            style.textContent =
                ".se-bridge{display:none !important;}" +
                `#${GRID_ID} tbody td{user-select:text;}`;
            document.head.appendChild(style);
        }

        const g = grid();
        if (!g || g.dataset.seReady === "1") return;
        g.dataset.seReady = "1";

        g.addEventListener(
            "keydown",
            (event) => {
                if (isEditing(event.target)) return;
                const cell = event.target.closest ? event.target.closest("td") : null;
                if (cell && cell.querySelector("input, textarea")) return;

                if (event.ctrlKey || event.metaKey) {
                    if (event.key === "c" && cell) {
                        navigator.clipboard.writeText(cellText(cell)).catch(() => {});
                        event.stopImmediatePropagation();
                        event.preventDefault();
                    }
                    return;
                }

                if (event.key === "Delete" || event.key === "Backspace") {
                    if (selected.length) {
                        seDelete();
                        event.stopImmediatePropagation();
                        event.preventDefault();
                    }
                    return;
                }
                if (event.key === "d" && selected.length) {
                    seDuplicate();
                    event.stopImmediatePropagation();
                    event.preventDefault();
                }
            },
            true
        );

        // 右键选中一行（不弹浏览器菜单），Shift + 右键则保留原生菜单
        g.addEventListener(
            "contextmenu",
            (event) => {
                if (event.shiftKey) return;
                const tr = event.target.closest ? event.target.closest("tr") : null;
                if (!tr) return;
                selectRow(tr);
                event.stopImmediatePropagation();
                event.preventDefault();
            },
            true
        );

        // Ctrl / ⌘ + 左键追加选中，普通左键清空选中
        g.addEventListener(
            "click",
            (event) => {
                const tr = event.target.closest ? event.target.closest("tr") : null;
                if (!tr) return;
                if (event.ctrlKey || event.metaKey) {
                    selectRow(tr);
                    event.stopImmediatePropagation();
                    event.preventDefault();
                } else {
                    clearSelection();
                }
            },
            true
        );
    }

    window.seInit = seInit;
    window.seDelete = seDelete;
    window.seDuplicate = seDuplicate;
    window.seRefreshStyles = seRefreshStyles;

    // 表格在页面加载之后才渲染，所以短暂轮询等它出现；出现后即停止，
    // 之后的重新绑定由 seInit 自身的 seReady 标记兜住。
    let attempts = 0;
    const timer = setInterval(() => {
        attempts += 1;
        seInit();
        if (document.getElementById(GRID_ID) || attempts > 40) clearInterval(timer);
    }, 500);
})();
