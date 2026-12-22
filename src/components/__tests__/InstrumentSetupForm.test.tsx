import { describe, it, expect, vi, beforeEach } from 'vitest';
import { render, renderHook, screen, waitFor } from '@testing-library/react';
import { userEvent } from '@testing-library/user-event';
import { useSessionPersistence } from '@/hooks/useSessionPersistence';
import { InstrumentSetupForm } from '../InstrumentSetupForm';

// Mock localStorage
const mockLocalStorage: Record<string, string> = {};

beforeEach(() => {
  // Reset localStorage mock
  Object.keys(mockLocalStorage).forEach(key => delete mockLocalStorage[key]);

  global.localStorage = {
    getItem: vi.fn((key: string) => mockLocalStorage[key] ?? null),
    setItem: vi.fn((key: string, value: string) => {
      mockLocalStorage[key] = value;
    }),
    removeItem: vi.fn((key: string) => {
      delete mockLocalStorage[key];
    }),
    clear: vi.fn(() => {
      Object.keys(mockLocalStorage).forEach(key => delete mockLocalStorage[key]);
    }),
    key: vi.fn(),
    length: 0,
  };
});

describe('InstrumentSetupForm - Basic Form Functionality', () => {
  it('renders required form fields', () => {
    const mockOnSubmit = vi.fn();
    render(<InstrumentSetupForm onSubmit={mockOnSubmit} />);

    // Verify core required fields are present
    expect(screen.getByLabelText(/Construct name/i)).toBeDefined();
    expect(screen.getByLabelText(/Construct definition/i)).toBeDefined();
    expect(screen.getByLabelText(/Target population/i)).toBeDefined();
    expect(screen.getByLabelText(/Response scale/i)).toBeDefined();
    expect(screen.getByLabelText(/Items per facet/i)).toBeDefined();
  });

  it('form validates required fields on submission', async () => {
    const mockOnSubmit = vi.fn();
    render(<InstrumentSetupForm onSubmit={mockOnSubmit} />);

    const user = userEvent.setup();

    // Try to submit without filling required fields
    const submitButton = screen.getByRole('button', { name: /Generate items/i });
    await user.click(submitButton);

    // Form should not call onSubmit with invalid data
    expect(mockOnSubmit).not.toHaveBeenCalled();
  });

  it('form submits with valid data', async () => {
    const mockOnSubmit = vi.fn();
    render(<InstrumentSetupForm onSubmit={mockOnSubmit} isPending={false} />);

    const user = userEvent.setup();

    // Fill required fields
    const constructNameInput = screen.getByLabelText(/Construct name/i);
    const constructDefInput = screen.getByLabelText(/Construct definition/i);
    const targetPopInput = screen.getByLabelText(/Target population/i);

    await user.type(constructNameInput, 'Test Construct');
    await user.type(constructDefInput, 'Definition here for testing');
    await user.type(targetPopInput, 'Adults');

    // Submit form
    const submitButton = screen.getByRole('button', { name: /Generate items/i });
    await user.click(submitButton);

    // Verify form submission
    await waitFor(() => {
      expect(mockOnSubmit).toHaveBeenCalled();
      const submitData = mockOnSubmit.mock.calls[0][0];
      expect(submitData.construct_name).toBe('Test Construct');
      expect(submitData.construct_definition).toBe('Definition here for testing');
      expect(submitData.target_population).toBe('Adults');
      // Model provider should default to claude
      expect(submitData.model_provider).toBe('claude');
    });
  });

  it('form data persists to localStorage on submission', async () => {
    const mockOnSubmit = vi.fn();
    render(<InstrumentSetupForm onSubmit={mockOnSubmit} isPending={false} />);

    const user = userEvent.setup();

    // Fill required fields
    const constructNameInput = screen.getByLabelText(/Construct name/i);
    const constructDefInput = screen.getByLabelText(/Construct definition/i);
    const targetPopInput = screen.getByLabelText(/Target population/i);

    await user.type(constructNameInput, 'Test Construct');
    await user.type(constructDefInput, 'Definition here for testing');
    await user.type(targetPopInput, 'Adults');

    // Submit form
    const submitButton = screen.getByRole('button', { name: /Generate items/i });
    await user.click(submitButton);

    // Verify localStorage was updated
    await waitFor(() => {
      expect(global.localStorage.setItem).toHaveBeenCalled();
      const setItemCalls = (global.localStorage.setItem as any).mock.calls;
      const savedData = setItemCalls.find((call: any[]) => call[0] === 'mapig-instrument-setup');
      expect(savedData).toBeDefined();

      if (savedData) {
        const parsedData = JSON.parse(savedData[1]);
        expect(parsedData.construct_name).toBe('Test Construct');
        expect(parsedData.model_provider).toBe('claude');
      }
    });
  });

  it('ignores an item count saved as a total and keeps the other saved fields', () => {
    mockLocalStorage['mapig-instrument-setup'] = JSON.stringify({ construct_name: 'Saved construct', item_count: 20 });
    render(<InstrumentSetupForm onSubmit={vi.fn()} />);

    expect((screen.getByLabelText(/Items per facet/i) as HTMLInputElement).value).toBe('5');
    expect((screen.getByLabelText(/Construct name/i) as HTMLInputElement).value).toBe('Saved construct');
  });

  it('loads back an item count saved per facet', async () => {
    mockLocalStorage['mapig-instrument-setup'] = JSON.stringify({
      construct_name: 'Saved construct', construct_definition: 'Definition here for testing', target_population: 'Adults',
    });
    const user = userEvent.setup();
    const first = render(<InstrumentSetupForm onSubmit={vi.fn()} />);
    await user.clear(screen.getByLabelText(/Items per facet/i));
    await user.type(screen.getByLabelText(/Items per facet/i), '8');
    await user.click(screen.getByRole('button', { name: /Generate items/i }));
    await waitFor(() => expect(global.localStorage.setItem).toHaveBeenCalled());
    first.unmount();

    render(<InstrumentSetupForm onSubmit={vi.fn()} />);

    expect((screen.getByLabelText(/Items per facet/i) as HTMLInputElement).value).toBe('8');
  });

  it.each([[undefined, 5], [8, 8]])('restores a session whose items per facet are %s as %s', (itemsPerFacet, expected) => {
    mockLocalStorage['mapig-ui-session-v2'] = JSON.stringify({ submittedSetup: { construct_name: 'Saved', item_count: 20 }, itemsPerFacet });

    const { result } = renderHook(() => useSessionPersistence());

    expect(result.current.submittedSetup).toEqual({ construct_name: 'Saved', item_count: expected });
    expect(JSON.parse(mockLocalStorage['mapig-ui-session-v2']).itemsPerFacet).toBe(expected);
  });

  it('GPT-5.2 toggle renders with default "Standard" label', () => {
    const mockOnSubmit = vi.fn();
    render(<InstrumentSetupForm onSubmit={mockOnSubmit} />);

    // Verify GPT-5.2 analytics toggle is present
    expect(screen.getByLabelText(/Analytics Model/i)).toBeDefined();

    // Default should show "Standard"
    expect(screen.getByText(/Standard/i)).toBeDefined();
    expect(screen.getByText(/Claude Sonnet for analytics/i)).toBeDefined();
  });

  it('GPT-5.2 toggle changes label when enabled', async () => {
    const mockOnSubmit = vi.fn();
    render(<InstrumentSetupForm onSubmit={mockOnSubmit} />);

    const user = userEvent.setup();

    // Find the GPT-5.2 analytics switch
    const analyticsSwitch = screen.getByLabelText(/Analytics Model/i);

    // Click to enable
    await user.click(analyticsSwitch);

    // Label should change to "GPT-5.2"
    await waitFor(() => {
      expect(screen.getByText(/GPT-5\.2/i)).toBeDefined();
      expect(screen.getByText(/Reasoning models for higher accuracy analytics/i)).toBeDefined();
    });
  });

  it('GPT-5.2 toggle updates form state to use_gpt52_analytics: true', async () => {
    const mockOnSubmit = vi.fn();
    render(<InstrumentSetupForm onSubmit={mockOnSubmit} isPending={false} />);

    const user = userEvent.setup();

    // Fill required fields
    const constructNameInput = screen.getByLabelText(/Construct name/i);
    const constructDefInput = screen.getByLabelText(/Construct definition/i);
    const targetPopInput = screen.getByLabelText(/Target population/i);

    await user.type(constructNameInput, 'Test Construct');
    await user.type(constructDefInput, 'Definition here for testing');
    await user.type(targetPopInput, 'Adults');

    // Enable GPT-5.2 analytics
    const analyticsSwitch = screen.getByLabelText(/Analytics Model/i);
    await user.click(analyticsSwitch);

    // Submit form
    const submitButton = screen.getByRole('button', { name: /Generate items/i });
    await user.click(submitButton);

    // Verify form submission includes use_gpt52_analytics: true
    await waitFor(() => {
      expect(mockOnSubmit).toHaveBeenCalled();
      const submitData = mockOnSubmit.mock.calls[0][0];
      expect(submitData.use_gpt52_analytics).toBe(true);
    });
  });
});
