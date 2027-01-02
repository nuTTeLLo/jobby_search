package errors

import (
	"errors"
)

var (
	ErrNotFound      = errors.New("record not found")
	ErrAlreadyExists = errors.New("record already exists")
	ErrInvalidInput  = errors.New("invalid input")
	// ErrConflict: the record changed since the request's data was read.
	ErrConflict = errors.New("record changed")
)
