import React, { useState } from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import BlockConditionEditor from './BlockConditionEditor';
import SequenceConditionPanel from './SequenceConditionPanel';
import SequencePreviewModal from './SequencePreviewModal';
import {
  BINGE_DEFAULT_WINDOW_MINUTES,
  BINGE_MAX_WINDOW_MINUTES,
  bingeWindowMinutes,
  bingeWindowText,
  defaultRule,
  describeBlockCondition,
  describeCondition,
  describeRule,
  needsPlaybackInfo,
} from '../utils/sequenceConditions';

const categories = [{ id: 1, name: 'House Intros' }];

let latest;
const Harness = ({ Editor = BlockConditionEditor, initial = { condition: null, otherwise: null } }) => {
  const [value, setValue] = useState(initial);
  latest = value;
  return <Editor condition={value.condition} otherwise={value.otherwise} onChange={setValue} categories={categories} />;
};

describe('binge_first rule wording', () => {
  test('describes the first episode of a binge by default', () => {
    expect(describeRule({ kind: 'binge_first' }))
      .toBe('the first episode of a binge (no episode of the show in the last 2 hours)');
    expect(describeRule({ kind: 'binge_first', window_minutes: 120 }))
      .toBe('the first episode of a binge (no episode of the show in the last 2 hours)');
  });

  test('describes the negated rule as continuing a binge', () => {
    expect(describeRule({ kind: 'binge_first', negate: true }))
      .toBe('another episode of the show started in the last 2 hours (continuing a binge)');
  });

  test('words custom windows in hours when whole, minutes otherwise', () => {
    expect(describeRule({ kind: 'binge_first', window_minutes: 90 }))
      .toBe('the first episode of a binge (no episode of the show in the last 90 minutes)');
    expect(describeRule({ kind: 'binge_first', window_minutes: 60 }))
      .toBe('the first episode of a binge (no episode of the show in the last 1 hour)');
    expect(describeRule({ kind: 'binge_first', window_minutes: 180 }))
      .toBe('the first episode of a binge (no episode of the show in the last 3 hours)');
    expect(describeRule({ kind: 'binge_first', window_minutes: 45, negate: true }))
      .toBe('another episode of the show started in the last 45 minutes (continuing a binge)');
    expect(describeRule({ kind: 'binge_first', window_minutes: 1 }))
      .toBe('the first episode of a binge (no episode of the show in the last 1 minute)');
  });

  test('reads in a condition and block summary', () => {
    const condition = { match: 'all', rules: [{ kind: 'binge_first', window_minutes: 120 }] };
    expect(describeCondition(condition))
      .toBe('the first episode of a binge (no episode of the show in the last 2 hours)');
    expect(describeBlockCondition(condition, null, id => categories.find(c => c.id === id)?.name))
      .toBe('Plays only when the first episode of a binge (no episode of the show in the last 2 hours). Otherwise, the block is skipped.');
  });
});

describe('binge_first rule defaults and window', () => {
  test('defaultRule starts at the 120 minute window', () => {
    expect(defaultRule('binge_first')).toEqual({ kind: 'binge_first', window_minutes: 120 });
    expect(BINGE_DEFAULT_WINDOW_MINUTES).toBe(120);
    expect(BINGE_MAX_WINDOW_MINUTES).toBe(1440);
  });

  test('bingeWindowMinutes defaults and clamps to 1..1440', () => {
    expect(bingeWindowMinutes({ kind: 'binge_first' })).toBe(120);
    expect(bingeWindowMinutes({ kind: 'binge_first', window_minutes: 'not a number' })).toBe(120);
    expect(bingeWindowMinutes({ kind: 'binge_first', window_minutes: '90' })).toBe(90);
    expect(bingeWindowMinutes({ kind: 'binge_first', window_minutes: 0 })).toBe(1);
    expect(bingeWindowMinutes({ kind: 'binge_first', window_minutes: -30 })).toBe(1);
    expect(bingeWindowMinutes({ kind: 'binge_first', window_minutes: 5000 })).toBe(1440);
    expect(bingeWindowMinutes(null)).toBe(120);
    expect(bingeWindowText({ kind: 'binge_first', window_minutes: 60 })).toBe('1 hour');
    expect(bingeWindowText({ kind: 'binge_first', window_minutes: 30 })).toBe('30 minutes');
  });

  test('binge_first needs playback info from Jellyfin or Emby', () => {
    expect(needsPlaybackInfo({ rules: [{ kind: 'binge_first', window_minutes: 120 }] })).toBe(true);
    expect(needsPlaybackInfo({ rules: [{ kind: 'binge_first', negate: true }] })).toBe(true);
    expect(needsPlaybackInfo({ rules: [{ kind: 'time_window', start: '18:00', end: '23:00' }] })).toBe(false);
  });
});

describe('binge_first in the condition editors', () => {
  test.each([
    ['the schedule form', BlockConditionEditor, 'Rule', 'Binge window in minutes'],
    ['the Sequence Builder', SequenceConditionPanel, 'Rule 1', 'Another episode of the show within (minutes)'],
  ])('%s edits the binge window and updates the summary', (_, Editor, ruleLabel, windowLabel) => {
    render(<Harness Editor={Editor} />);
    fireEvent.click(screen.getByRole('button', { name: /add a condition/i }));
    fireEvent.change(screen.getByLabelText(ruleLabel), { target: { value: 'binge_first' } });
    expect(latest.condition.rules[0]).toEqual({ kind: 'binge_first', window_minutes: 120 });
    expect(screen.getByText(/the first episode of a binge \(no episode of the show in the last 2 hours\)/)).toBeInTheDocument();
    expect(screen.getByText(/Jellyfin & Emby only/)).toBeInTheDocument();

    const input = screen.getByLabelText(windowLabel);
    expect(input).toHaveValue(120);
    fireEvent.change(input, { target: { value: '90' } });
    expect(latest.condition.rules[0]).toEqual({ kind: 'binge_first', window_minutes: 90 });
    expect(screen.getByText(/in the last 90 minutes\)/)).toBeInTheDocument();

    fireEvent.change(input, { target: { value: '60' } });
    expect(latest.condition.rules[0].window_minutes).toBe(60);
    expect(screen.getByText(/in the last 1 hour\)/)).toBeInTheDocument();

    fireEvent.change(input, { target: { value: '5000' } });
    expect(latest.condition.rules[0].window_minutes).toBe(1440);
  });

  test('switching the rule to binge_first keeps the when/unless choice', () => {
    render(<Harness />);
    fireEvent.click(screen.getByRole('button', { name: /add a condition/i }));
    fireEvent.change(screen.getByLabelText('When or unless'), { target: { value: 'unless' } });
    fireEvent.change(screen.getByLabelText('Rule'), { target: { value: 'binge_first' } });
    expect(latest.condition.rules[0]).toEqual({ kind: 'binge_first', window_minutes: 120, negate: true });
    expect(screen.getByText(/another episode of the show started in the last 2 hours \(continuing a binge\)/)).toBeInTheDocument();
  });
});

describe('binge_first in the sequence preview', () => {
  const blocks = [{
    id: 7,
    type: 'random',
    category_id: 1,
    count: 1,
    label: 'Prerolls',
    condition: { match: 'all', rules: [{ kind: 'binge_first', window_minutes: 120 }] },
  }];

  let fetchMock;
  beforeEach(() => {
    fetchMock = jest.fn(() => Promise.resolve({
      ok: true,
      json: () => Promise.resolve({ blocks: [{ outcome: 'plays' }] }),
    }));
    global.fetch = fetchMock;
  });

  afterEach(() => {
    delete global.fetch;
  });

  const evaluateCalls = () => fetchMock.mock.calls
    .map(([url]) => String(url))
    .filter(url => url.startsWith('/sequences/evaluate-conditions'));

  test('previewing a later episode asks for binge=later and media_type=episode', async () => {
    render(
      <SequencePreviewModal
        isOpen
        onClose={jest.fn()}
        blocks={blocks}
        categories={categories}
        prerolls={[]}
        sequenceName="Binge test"
        apiUrl={(path) => path}
      />
    );

    const select = await screen.findByLabelText('Preview binge session');
    await waitFor(() => expect(evaluateCalls().length).toBeGreaterThan(0));
    // Opening the preview checks the conditions once with no binge position set.
    expect(evaluateCalls().every(url => !new URLSearchParams(url.split('?')[1] || '').has('binge'))).toBe(true);
    const before = evaluateCalls().length;

    fireEvent.change(select, { target: { value: 'later' } });

    await waitFor(() => expect(evaluateCalls().length).toBeGreaterThan(before));
    const params = new URLSearchParams(evaluateCalls().slice(-1)[0].split('?')[1]);
    expect(params.get('binge')).toBe('later');
    expect(params.get('media_type')).toBe('episode');

    // The conditions note says which binge position was previewed.
    expect(await screen.findByText(/a later episode of the same show/)).toBeInTheDocument();
    expect(screen.getByText(/the first episode of a binge \(no episode of the show in the last 2 hours\)/)).toBeInTheDocument();
  });

  test('previewing the first episode asks for binge=first and media_type=episode', async () => {
    render(
      <SequencePreviewModal
        isOpen
        onClose={jest.fn()}
        blocks={blocks}
        categories={categories}
        prerolls={[]}
        sequenceName="Binge test"
        apiUrl={(path) => path}
      />
    );

    const select = await screen.findByLabelText('Preview binge session');
    await waitFor(() => expect(evaluateCalls().length).toBeGreaterThan(0));
    const before = evaluateCalls().length;

    fireEvent.change(select, { target: { value: 'first' } });

    await waitFor(() => expect(evaluateCalls().length).toBeGreaterThan(before));
    const params = new URLSearchParams(evaluateCalls().slice(-1)[0].split('?')[1]);
    expect(params.get('binge')).toBe('first');
    expect(params.get('media_type')).toBe('episode');
    expect(await screen.findByText(/starting now, the first episode of a show:/)).toBeInTheDocument();
  });

  test('the binge session picker is only offered when the sequence has a binge rule', () => {
    render(
      <SequencePreviewModal
        isOpen
        onClose={jest.fn()}
        blocks={[{ id: 1, type: 'random', category_id: 1, count: 1 }]}
        categories={categories}
        prerolls={[]}
        apiUrl={(path) => path}
      />
    );
    expect(screen.queryByLabelText('Preview binge session')).not.toBeInTheDocument();
  });
});
