# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Navadeep Pantulwar
"""Build a small, realistic student folder to try deskfind on (no personal data).

The traps are deliberate:
* the newest file saved in November is an ML assignment, not a lab manual
  -> "last lab manual in nov" must filter by meaning before sorting by date;
* the lab manual exists as .docx, an exported .pdf and a copy of that pdf in Downloads;
* an edited "final" version and a classmate's version were saved in December.
"""
from __future__ import annotations

import json
import os
import shutil
import textwrap
from datetime import datetime
from pathlib import Path

HEADER = "Department of Computer Science and Engineering\nStudent: A. Kumar    Roll No: CSE-AI-24-001    Batch: B2"

DBMS_6_10 = """Database Management Systems Laboratory - Lab Manual (Experiments 6 to 10)

Experiment 6: Joins
Aim: To retrieve data from multiple tables using inner join, left outer join, right outer join and full outer join.
Description: A join combines rows from two or more tables based on a related column. We use the EMPLOYEE and DEPARTMENT tables created in experiment 2.
Queries: SELECT e.name, d.dept_name FROM employee e INNER JOIN department d ON e.dept_id = d.dept_id;
SELECT e.name, d.dept_name FROM employee e LEFT JOIN department d ON e.dept_id = d.dept_id;
Output: The inner join returned 9 rows. The left join returned 11 rows because two employees have no department.
Result: Joins were executed successfully and the outputs were verified.

Experiment 7: Nested Queries and Subqueries
Aim: To write nested queries using IN, EXISTS, ANY and ALL operators.
Description: A subquery is a query inside another query. Correlated subqueries are evaluated once for every row of the outer query.
Queries: SELECT name FROM employee WHERE salary > (SELECT AVG(salary) FROM employee);
SELECT dept_name FROM department d WHERE EXISTS (SELECT 1 FROM employee e WHERE e.dept_id = d.dept_id);
Output: Four employees earn more than the average salary.
Result: Nested queries were written and executed successfully.

Experiment 8: Views
Aim: To create, update and drop views and to understand updatable views.
Description: A view is a virtual table defined by a query. Views hide complexity and restrict access to sensitive columns.
Queries: CREATE VIEW emp_public AS SELECT emp_id, name, dept_id FROM employee;
SELECT * FROM emp_public; DROP VIEW emp_public;
Output: The view displayed employee details without the salary column.
Result: Views were created and used successfully.

Experiment 9: Triggers
Aim: To create row level triggers that maintain an audit log of salary changes.
Description: A trigger is a stored program that runs automatically before or after an insert, update or delete.
Queries: CREATE TRIGGER salary_audit AFTER UPDATE ON employee FOR EACH ROW INSERT INTO audit_log VALUES (OLD.emp_id, OLD.salary, NEW.salary, NOW());
Output: Updating the salary of employee 104 added one row to audit_log.
Result: The trigger fired correctly for every update.

Experiment 10: Stored Procedures and Cursors
Aim: To write stored procedures with parameters and to process rows using a cursor.
Description: A stored procedure is a named block of SQL statements stored in the database. A cursor lets the procedure process a result set one row at a time.
Queries: CREATE PROCEDURE raise_salary(IN pct INT) BEGIN UPDATE employee SET salary = salary * (1 + pct / 100); END;
CALL raise_salary(10);
Output: All salaries increased by ten percent.
Result: The stored procedure and cursor programs were executed successfully."""

DBMS_1_5 = """Database Management Systems Laboratory - Lab Manual (Experiments 1 to 5)

Experiment 1: Data Definition Language
Aim: To create, alter and drop tables using DDL commands.
Description: DDL statements define the structure of the database. CREATE builds a table, ALTER changes it and DROP removes it.
Queries: CREATE TABLE student (roll_no INT PRIMARY KEY, name VARCHAR(40), branch VARCHAR(10));
ALTER TABLE student ADD COLUMN email VARCHAR(60);
Output: The student table was created with four columns.
Result: DDL commands were executed successfully.

Experiment 2: Data Manipulation Language
Aim: To insert, update and delete records using DML commands.
Description: DML statements change the data stored in tables. We create the EMPLOYEE and DEPARTMENT tables used in later experiments.
Queries: INSERT INTO employee VALUES (101, 'Asha', 50000, 1); UPDATE employee SET salary = 55000 WHERE emp_id = 101;
Output: Eleven employee rows and five department rows were inserted.
Result: DML commands were executed successfully.

Experiment 3: Integrity Constraints
Aim: To apply primary key, foreign key, unique, not null and check constraints.
Description: Constraints keep the data valid. A foreign key ensures every employee belongs to an existing department.
Queries: ALTER TABLE employee ADD CONSTRAINT fk_dept FOREIGN KEY (dept_id) REFERENCES department(dept_id);
Output: Inserting an employee with department 99 failed with a foreign key error.
Result: Constraints were enforced successfully.

Experiment 4: Aggregate Functions
Aim: To use COUNT, SUM, AVG, MIN and MAX on employee data.
Description: Aggregate functions summarise many rows into a single value.
Queries: SELECT COUNT(*), AVG(salary), MAX(salary) FROM employee;
Output: The average salary was 61200.
Result: Aggregate functions were used successfully.

Experiment 5: GROUP BY and HAVING
Aim: To group rows and filter groups using GROUP BY and HAVING.
Description: GROUP BY forms groups of rows with the same value; HAVING filters those groups.
Queries: SELECT dept_id, COUNT(*) FROM employee GROUP BY dept_id HAVING COUNT(*) > 2;
Output: Two departments have more than two employees.
Result: Grouping queries were executed successfully."""

OS_MANUAL = """Operating Systems Laboratory - Lab Manual

Experiment 1: FCFS CPU Scheduling
Aim: To simulate first come first served scheduling and compute waiting and turnaround time.
Procedure: Read burst times, compute waiting time as the sum of previous bursts, print the Gantt chart.
Output: Average waiting time 17 ms, average turnaround time 27 ms.
Result: FCFS scheduling was simulated successfully.

Experiment 2: Round Robin Scheduling
Aim: To simulate round robin scheduling with a time quantum of 4 ms.
Procedure: Use a ready queue; run each process for one quantum and move it to the back of the queue.
Output: Average waiting time 11.6 ms.
Result: Round robin scheduling was simulated successfully.

Experiment 3: Banker's Algorithm
Aim: To find a safe sequence using the Banker's algorithm for deadlock avoidance.
Procedure: Compute the need matrix, then repeatedly find a process whose need is less than available.
Output: Safe sequence P1 P3 P4 P0 P2.
Result: The system was found to be in a safe state.

Experiment 4: Page Replacement
Aim: To simulate FIFO and LRU page replacement and count page faults.
Procedure: Process the reference string with three frames and count faults for each policy.
Output: FIFO produced 15 page faults and LRU produced 12.
Result: Page replacement algorithms were simulated successfully."""

ML_ASSIGNMENT = """Machine Learning - Assignment 2: Linear Regression from Scratch

1. Derive the gradient of the mean squared error loss with respect to the weights and bias.
2. Implement batch gradient descent in NumPy without using scikit-learn.
3. Train on the housing dataset with learning rates 0.1, 0.01 and 0.001 and plot the loss curves.
4. Compare your coefficients with sklearn.linear_model.LinearRegression.
Observations: a learning rate of 0.1 diverged, 0.01 converged in 300 epochs and 0.001 needed 3000 epochs.
Feature scaling with standardisation reduced the number of epochs by a factor of five.
The closed form normal equation gave the same coefficients up to four decimal places.
Conclusion: gradient descent with standardised features matches the analytical solution."""

NOTES_GD = """# Gradient descent notes

- Update rule: w = w - lr * dL/dw
- Too large a learning rate overshoots and diverges; too small is slow.
- Momentum keeps a running average of gradients; Adam also scales by the squared gradients.
- Always standardise features before gradient descent.
- Stochastic gradient descent uses one sample, mini batch uses 32 to 256 samples.
"""

APP_PY = '''"""Weather dashboard: fetches a forecast and prints a 3 day summary."""
import json
import urllib.request


def forecast(city: str) -> dict:
    url = f"https://example.invalid/api/forecast?city={city}"
    with urllib.request.urlopen(url, timeout=10) as resp:
        return json.load(resp)


def summary(data: dict) -> str:
    days = data.get("days", [])[:3]
    return "\\n".join(f"{d['date']}: {d['min']}-{d['max']} C, {d['sky']}" for d in days)


if __name__ == "__main__":
    print(summary(forecast("Amaravati")))
'''


def _edit(text: str, replacements: list[tuple[str, str]], extra: str = "") -> str:
    for old, new in replacements:
        text = text.replace(old, new)
    return text + ("\n\n" + extra if extra else "")


def _docx(path: Path, text: str, header: str = "") -> None:
    from docx import Document

    doc = Document()
    if header:
        for line in header.splitlines():
            doc.sections[0].header.add_paragraph(line)
    for line in text.splitlines():
        doc.add_paragraph(line)
    doc.save(str(path))


def _pdf(path: Path, text: str) -> None:
    import pymupdf

    doc = pymupdf.open()
    lines: list[str] = []
    for para in text.splitlines():
        lines += textwrap.wrap(para, 95, break_long_words=False, break_on_hyphens=False) or [""]
    page, y = None, 0
    for line in lines:
        if page is None or y > 790:
            page, y = doc.new_page(), 60
        page.insert_text((50, y), line, fontsize=9.5)
        y += 13
    doc.save(str(path))
    doc.close()


def _pptx(path: Path, slides: list[tuple[str, str]]) -> None:
    from pptx import Presentation

    prs = Presentation()
    for title, body in slides:
        s = prs.slides.add_slide(prs.slide_layouts[1])
        s.shapes.title.text = title
        s.placeholders[1].text = body
    prs.save(str(path))


def _xlsx(path: Path) -> None:
    from openpyxl import Workbook

    wb = Workbook()
    ws = wb.active
    ws.title = "Internal marks"
    ws.append(["Subject", "Quiz 1", "Quiz 2", "Lab", "Total"])
    for row in [["DBMS", 8, 9, 18, 35], ["OS", 7, 8, 17, 32], ["ML", 9, 9, 19, 37]]:
        ws.append(row)
    wb.save(str(path))


def _ipynb(path: Path) -> None:
    nb = {
        "cells": [
            {"cell_type": "markdown", "metadata": {}, "source": ["# Linear regression with gradient descent"]},
            {"cell_type": "code", "metadata": {}, "execution_count": None, "outputs": [],
             "source": ["import numpy as np\n", "w = np.zeros(3)\n", "for epoch in range(300):\n",
                        "    grad = X.T @ (X @ w - y) / len(y)\n", "    w -= 0.01 * grad\n"]},
        ],
        "metadata": {}, "nbformat": 4, "nbformat_minor": 5,
    }
    path.write_text(json.dumps(nb, indent=1), encoding="utf-8")


def make_demo_corpus(out: Path, year: int | None = None) -> list[Path]:
    """Create the demo folder. `year` is the year of the November used in the story."""
    now = datetime.now()
    year = year or (now.year if now.month == 12 else now.year - 1)
    out = Path(out)
    if out.exists():
        shutil.rmtree(out)
    d = {name: out / name for name in [
        "Sem3/DBMS Lab", "Sem3/OS Lab", "Sem3/ML", "Downloads", "Desktop", "Shared", "Projects/weather_app",
    ]}
    for p in d.values():
        p.mkdir(parents=True, exist_ok=True)

    def at(month, day, hour=10, minute=0, y=year):
        return datetime(y, month, day, hour, minute).timestamp()

    made: list[tuple[Path, float]] = []

    def add(path: Path, ts: float):
        made.append((path, ts))
        return path

    # The story: the DBMS manual for experiments 6-10, finished on 21 Nov.
    _docx(add(d["Sem3/DBMS Lab"] / "DBMS_Lab_Manual_Exp6-10.docx", at(11, 21, 17, 40)), DBMS_6_10, HEADER)
    _pdf(add(d["Sem3/DBMS Lab"] / "DBMS_Lab_Manual_Exp6-10.pdf", at(11, 21, 17, 55)), DBMS_6_10)
    shutil.copy2(d["Sem3/DBMS Lab"] / "DBMS_Lab_Manual_Exp6-10.pdf",
                 add(d["Downloads"] / "DBMS_Lab_Manual_Exp6-10 (1).pdf", at(11, 21, 17, 55)))

    edited = _edit(DBMS_6_10, [
        ("The inner join returned 9 rows. The left join returned 11 rows because two employees have no department.",
         "The inner join returned 10 rows and the left join returned 11 rows; one employee has no department."),
        ("Four employees earn more than the average salary.", "Five employees earn more than the average salary."),
        ("Updating the salary of employee 104 added one row to audit_log.",
         "Updating the salaries of employees 104 and 107 added two rows to audit_log."),
    ], extra="Viva questions: What is the difference between a view and a table? When does a BEFORE trigger run? "
              "Why are cursors slower than set based queries?")
    _docx(add(d["Desktop"] / "lab manual final.docx", at(12, 2, 21, 15)), edited, HEADER)

    classmate = _edit(DBMS_6_10, [
        ("To retrieve data from multiple tables using inner join, left outer join, right outer join and full outer join.",
         "To combine rows of the employee and department tables using different types of joins."),
        ("To create row level triggers that maintain an audit log of salary changes.",
         "To write a trigger that records every salary update in an audit table."),
        ("All salaries increased by ten percent.", "Every salary was raised by 10 percent."),
    ])
    _docx(add(d["Shared"] / "Classmate_DBMS_Exp6-10.docx", at(12, 3, 9, 30)),
          classmate, HEADER.replace("A. Kumar", "R. Varma").replace("001", "017"))

    # Same subject, different experiments (related, not a copy).
    _docx(add(d["Sem3/DBMS Lab"] / "DBMS_Lab_Manual_Exp1-5.docx", at(10, 10, 16)), DBMS_1_5, HEADER)
    _pptx(add(d["Sem3/DBMS Lab"] / "Joins_presentation.pptx", at(10, 15, 11)), [
        ("SQL Joins", "Inner, left, right and full outer joins"),
        ("Inner join", "Returns rows with matching keys in both tables"),
    ])
    # Another lab manual saved earlier in November.
    _pdf(add(d["Sem3/OS Lab"] / "OS_Lab_Manual.pdf", at(11, 5, 14)), OS_MANUAL)

    # Distractors: newer November files that are NOT lab manuals.
    _docx(add(d["Sem3/ML"] / "Assignment2_LinearRegression.docx", at(11, 28, 23, 10)), ML_ASSIGNMENT)
    add(d["Sem3/ML"] / "notes_gradient_descent.md", at(11, 27, 20)).write_text(NOTES_GD, encoding="utf-8")
    _ipynb(add(d["Sem3/ML"] / "linear_regression.ipynb", at(11, 26, 19)))
    _xlsx(add(out / "Sem3" / "internal_marks.xlsx", at(11, 10, 12)))
    add(d["Projects/weather_app"] / "app.py", at(11, 30, 22)).write_text(APP_PY, encoding="utf-8")

    for path, ts in made:
        os.utime(path, (ts, ts))
    return [p for p, _ in made]
