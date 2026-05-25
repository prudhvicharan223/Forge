package com.example.ui.chat

import android.app.Application
import androidx.lifecycle.AndroidViewModel
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewModelScope
import com.example.data.local.AppDatabase
import com.example.data.model.ChatMessage
import com.example.data.repository.ChatRepository
import com.example.ui.persona.ChatPersona
import com.example.ui.persona.Personas
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.SharingStarted
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.flatMapLatest
import kotlinx.coroutines.flow.stateIn
import kotlinx.coroutines.launch

class ChatViewModel(
    application: Application,
    private val repository: ChatRepository
) : AndroidViewModel(application) {

    private val _selectedPersona = MutableStateFlow<ChatPersona>(Personas.default)
    val selectedPersona: StateFlow<ChatPersona> = _selectedPersona.asStateFlow()

    private val _isGenerating = MutableStateFlow(false)
    val isGenerating: StateFlow<Boolean> = _isGenerating.asStateFlow()

    private val _errorMessage = MutableStateFlow<String?>(null)
    val errorMessage: StateFlow<String?> = _errorMessage.asStateFlow()

    // Dynamically retrieve the session ID depending on target persona
    private val currentSessionId: String
        get() = "session_${_selectedPersona.value.name.lowercase()}"

    // Use flatMapLatest so that whenever the selected persona changes, the Flow automatically pulls correct Room records!
    @OptIn(ExperimentalCoroutinesApi::class)
    val chatMessages: StateFlow<List<ChatMessage>> = _selectedPersona
        .flatMapLatest { persona ->
            repository.getMessages("session_${persona.name.lowercase()}")
        }
        .stateIn(
            scope = viewModelScope,
            started = SharingStarted.WhileSubscribed(5000),
            initialValue = emptyList()
        )

    fun selectPersona(persona: ChatPersona) {
        _selectedPersona.value = persona
        _errorMessage.value = null // clear screen errors on swap
    }

    fun sendMessage(text: String) {
        if (text.isBlank() || _isGenerating.value) return

        val activeSession = currentSessionId
        val activePersona = _selectedPersona.value

        viewModelScope.launch {
            _errorMessage.value = null
            _isGenerating.value = true

            // 1. Save and Render user prompt first
            val userMsg = ChatMessage(
                sender = "user",
                text = text.trim(),
                sessionId = activeSession,
                personaName = activePersona.name
            )
            repository.saveMessage(userMsg)

            try {
                // 2. Query Gemini engine
                val response = repository.generateBotResponse(
                    sessionId = activeSession,
                    systemPrompt = activePersona.systemPrompt
                )

                // 3. Save assistant response
                val assistantMsg = ChatMessage(
                    sender = "assistant",
                    text = response,
                    sessionId = activeSession,
                    personaName = activePersona.name
                )
                repository.saveMessage(assistantMsg)
            } catch (e: Exception) {
                _errorMessage.value = e.message ?: "An unexpected connection issue occurred."
                
                // Save a failure response in the chat thread as well for native feed feedback
                repository.saveMessage(
                    ChatMessage(
                        sender = "system",
                        text = "I encountered an error trying to search: ${e.message}",
                        sessionId = activeSession,
                        personaName = activePersona.name
                    )
                )
            } finally {
                _isGenerating.value = false
            }
        }
    }

    fun clearHistory() {
        val activeSession = currentSessionId
        viewModelScope.launch {
            repository.clearSession(activeSession)
            _errorMessage.value = null
        }
    }

    fun dismissError() {
        _errorMessage.value = null
    }

    class Factory(
        private val application: Application,
        private val repository: ChatRepository
    ) : ViewModelProvider.Factory {
        @Suppress("UNCHECKED_CAST")
        override fun <T : ViewModel> create(modelClass: Class<T>): T {
            if (modelClass.isAssignableFrom(ChatViewModel::class.java)) {
                return ChatViewModel(application, repository) as T
            }
            throw IllegalArgumentException("Unknown ViewModel class")
        }
    }
}
